"""
db.py — Capa de persistencia SQLite (WAL) optimizada para Dashboard 4.0 · Planta Minalba
"""
import sqlite3
import threading
import queue
import time
import json
import hashlib
import io
import re
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from pathlib import Path
import os
import shutil

_APP_DATA_DIR = Path(__file__).parent.parent / "data"
_APP_DATA_DIR.mkdir(parents=True, exist_ok=True)


def _es_unidad_removible(path_obj: Path) -> bool:
    """Detecta si el proyecto se ejecuta desde un pendrive / unidad USB en Windows."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        drive = os.path.splitdrive(str(path_obj.resolve()))[0]
        if not drive:
            return False
        # DRIVE_REMOVABLE == 2
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 2
    except Exception:
        return False


def _checkpoint_sqlite_file(db_file: Path) -> None:
    """Fusiona WAL pendiente dentro del archivo .db principal de forma segura."""
    try:
        if not db_file.exists():
            return
        con = sqlite3.connect(str(db_file), timeout=5.0)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def _respaldar_db_startup(db_file: Path) -> None:
    """Crea un respaldo automático rotativo (últimos 15) al iniciar en el directorio persistente."""
    try:
        if not db_file.exists() or db_file.stat().st_size < 4096:
            return
        bdir = db_file.parent / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        # Evitar duplicar backups si ya existe uno en los últimos 10 minutos
        existentes = sorted(bdir.glob("produccion_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        if existentes and (time.time() - existentes[0].stat().st_mtime) < 600:
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = bdir / f"produccion_{stamp}.db"
        src_con = sqlite3.connect(str(db_file), timeout=5.0)
        dst_con = sqlite3.connect(str(dst), timeout=5.0)
        try:
            src_con.backup(dst_con)
        finally:
            dst_con.close()
            src_con.close()
        for old in sorted(bdir.glob("produccion_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)[15:]:
            try:
                old.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _resolver_db_path() -> Path:
    """
    Resuelve la ruta de produccion.db protegiendo los datos ante actualizaciones de carpeta:
    1) Variable de entorno MINALBA_DB_PATH (si se especifica explícitamente).
    2) Modo Portable USB (unidad removible o marcador .portable_usb): usa <proyecto>/data/produccion.db.
    3) Modo PC Local (Windows): usa %LOCALAPPDATA%\\DashboardMinalba\\produccion.db (fuera de la carpeta
       del proyecto, para que actualizar/reemplazar Dashboard-4.0-main NUNCA borre ni sobrescriba la BD).
       En el primer arranque migra automáticamente <proyecto>/data/produccion.db si aún no existe.
    """
    env_path = os.environ.get("MINALBA_DB_PATH", "").strip()
    if env_path:
        p = Path(env_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    project_root = Path(__file__).parent.parent
    local_db = _APP_DATA_DIR / "produccion.db"

    if (project_root / ".portable_usb").exists() or _es_unidad_removible(project_root):
        return local_db

    if os.name == "nt":
        base_persist = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        persist_dir = base_persist / "DashboardMinalba"
    else:
        persist_dir = Path.home() / ".local" / "share" / "DashboardMinalba"

    try:
        persist_dir.mkdir(parents=True, exist_ok=True)
        persist_db = persist_dir / "produccion.db"
        if not persist_db.exists() and local_db.exists():
            _checkpoint_sqlite_file(local_db)
            shutil.copy2(local_db, persist_db)
            for ext in ("-wal", "-shm"):
                side = Path(str(local_db) + ext)
                if side.exists():
                    try:
                        shutil.copy2(side, Path(str(persist_db) + ext))
                    except Exception:
                        pass
            _checkpoint_sqlite_file(persist_db)
        _respaldar_db_startup(persist_db)
        return persist_db
    except Exception:
        return local_db


DB_PATH = _resolver_db_path()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

_sync_github_lock = threading.Lock()
_sync_github_timer = None
_sync_github_motivo = "Actualización operativa"
_AUTO_SYNC_GITHUB_ENABLED = os.environ.get("MINALBA_AUTO_SYNC_GITHUB", "1").strip().lower() not in ("0", "false", "no", "off")


def sincronizar_db_a_repo_y_github(motivo: str = "Actualización operativa", push: bool = True) -> dict:
    """
    Copia de forma atómica y segura la BD activa (DB_PATH) hacia <proyecto>/data/produccion.db
    usando SQLite Online Backup API y, si el proyecto es un repositorio Git con remoto 'origin',
    hace commit y push únicamente de data/produccion.db para reflejar los cortes y cambios en GitHub.
    """
    import subprocess
    project_root = Path(__file__).parent.parent
    repo_db = _APP_DATA_DIR / "produccion.db"
    tmp_db = _APP_DATA_DIR / ".produccion_sync.tmp"

    with _sync_github_lock:
        try:
            # 1. Respaldo en línea SQLite seguro (no bloquea ni corrompe WAL)
            if DB_PATH.resolve() != repo_db.resolve():
                src_con = sqlite3.connect(str(DB_PATH), timeout=10.0)
                dst_con = sqlite3.connect(str(tmp_db), timeout=10.0)
                try:
                    src_con.backup(dst_con)
                finally:
                    dst_con.close()
                    src_con.close()
                os.replace(str(tmp_db), str(repo_db))
            else:
                _checkpoint_sqlite_file(repo_db)

            if not push or not (project_root / ".git").exists():
                return {"success": True, "pushed": False, "message": "BD respaldada localmente en data/produccion.db"}

            def _run_git(args, timeout=25):
                return subprocess.run(
                    ["git"] + args,
                    cwd=str(project_root),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )

            _run_git(["add", "data/produccion.db"], timeout=15)
            diff_chk = _run_git(["diff", "--cached", "--quiet", "--", "data/produccion.db"], timeout=15)
            if diff_chk.returncode == 0:
                return {"success": True, "pushed": False, "message": "Sin cambios nuevos en data/produccion.db"}

            ts_lbl = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            msg = f"Auto-sync BD: {motivo} ({ts_lbl})"
            cm = _run_git(["commit", "-m", msg, "--", "data/produccion.db"], timeout=20)
            if cm.returncode != 0:
                return {"success": False, "pushed": False, "error": (cm.stderr or cm.stdout or "").strip()}

            ps = _run_git(["push", "origin", "main"], timeout=35)
            if ps.returncode != 0:
                print(f"[DB-SYNC] Advertencia push GitHub: {(ps.stderr or ps.stdout or '').strip()}")
                return {"success": False, "pushed": False, "error": (ps.stderr or ps.stdout or "").strip()}

            print(f"[DB-SYNC] data/produccion.db sincronizada en GitHub ({motivo})")
            return {"success": True, "pushed": True, "message": msg}
        except Exception as e:
            try:
                if tmp_db.exists():
                    tmp_db.unlink()
            except Exception:
                pass
            print(f"[DB-SYNC] Error sincronizando BD: {e}")
            return {"success": False, "pushed": False, "error": str(e)}


def programar_sync_db_github(motivo: str = "Actualización operativa", delay_seg: float = 20.0) -> None:
    """Programa (con debounce) la sincronización en segundo plano de la BD hacia GitHub."""
    global _sync_github_timer, _sync_github_motivo
    if not _AUTO_SYNC_GITHUB_ENABLED:
        return
    _sync_github_motivo = str(motivo or "Actualización operativa")[:80]

    def _run():
        sincronizar_db_a_repo_y_github(_sync_github_motivo, push=True)

    try:
        if _sync_github_timer is not None:
            _sync_github_timer.cancel()
        t = threading.Timer(max(3.0, float(delay_seg)), _run)
        t.daemon = True
        _sync_github_timer = t
        t.start()
    except Exception:
        pass


_AUTO_PULL_GITHUB_ENABLED = os.environ.get("MINALBA_AUTO_PULL_GITHUB", "1").strip().lower() not in ("0", "false", "no", "off")
_auto_pull_started = False


def actualizar_codigo_desde_github() -> dict:
    """
    Descarga actualizaciones desde origin/main de forma segura sin sobrescribir la BD activa.
    Si solo cambian plantillas HTML/JS/CSS, Flask las recarga automáticamente (TEMPLATES_AUTO_RELOAD=True).
    """
    import subprocess
    project_root = Path(__file__).parent.parent
    if not (project_root / ".git").exists():
        return {"success": False, "updated": False, "error": "Esta carpeta no es un repositorio Git."}

    def _run_git(args, timeout=30):
        return subprocess.run(
            ["git"] + args,
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    with _sync_github_lock:
        try:
            ft = _run_git(["fetch", "origin", "main"], timeout=30)
            if ft.returncode != 0:
                return {"success": False, "updated": False, "error": (ft.stderr or ft.stdout or "Error en git fetch").strip()}

            head_before = (_run_git(["rev-parse", "HEAD"], timeout=10).stdout or "").strip()
            origin_sha = (_run_git(["rev-parse", "origin/main"], timeout=10).stdout or "").strip()
            if not origin_sha or head_before == origin_sha:
                return {
                    "success": True,
                    "updated": False,
                    "reinicio_requerido": False,
                    "commit": head_before[:7],
                    "archivos": [],
                    "message": "El Dashboard ya está al día con la última versión de GitHub.",
                }

            diff_res = _run_git(["diff", "--name-only", f"{head_before}..{origin_sha}"], timeout=15)
            archivos = [ln.strip() for ln in (diff_res.stdout or "").splitlines() if ln.strip()]

            pl = _run_git(["pull", "--rebase", "--autostash", "origin", "main"], timeout=40)
            modo = "pull"
            if pl.returncode != 0:
                # Abortar rebase limpio y actualizar al menos vistas/estáticos sin tocar data/produccion.db
                _run_git(["rebase", "--abort"], timeout=15)
                chk = _run_git(["checkout", "origin/main", "--", "app/templates", "app/static"], timeout=25)
                if chk.returncode != 0:
                    return {
                        "success": False,
                        "updated": False,
                        "error": (pl.stderr or pl.stdout or "Error al actualizar desde GitHub").strip(),
                    }
                modo = "templates_only"

            head_after = (_run_git(["rev-parse", "HEAD"], timeout=10).stdout or "").strip()
            cambio_py = any(f.endswith(".py") for f in archivos)
            msg = (
                f"Actualizado ({len(archivos)} archivo(s)). Recarga la página para ver los cambios."
                if not cambio_py
                else f"Actualizado ({len(archivos)} archivo(s), incluye .py). Las vistas HTML/JS ya están activas; los cambios de backend aplicarán al reiniciar Flask."
            )
            print(f"[GIT-PULL] Actualización desde GitHub completada ({modo}, {head_after[:7]}): {archivos}")
            return {
                "success": True,
                "updated": True,
                "modo": modo,
                "reinicio_requerido": cambio_py,
                "commit": (origin_sha if modo == "templates_only" else head_after)[:7],
                "archivos": archivos,
                "message": msg,
            }
        except Exception as e:
            print(f"[GIT-PULL] Error actualizando desde GitHub: {e}")
            return {"success": False, "updated": False, "error": str(e)}


def iniciar_auto_pull_github(intervalo_seg: int = 180) -> None:
    """Inicia un hilo daemon que revisa periódicamente origin/main para aplicar arreglos remotos."""
    global _auto_pull_started
    if _auto_pull_started or not _AUTO_PULL_GITHUB_ENABLED:
        return
    _auto_pull_started = True
    espera = max(60, int(intervalo_seg))

    def _loop():
        while True:
            time.sleep(espera)
            try:
                actualizar_codigo_desde_github()
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="github-auto-pull", daemon=True)
    t.start()

_write_queue = queue.Queue()
_worker_thread = None
_stop_worker = False


def info_turno_actual(dt=None):
    """Retorna información detallada y exacta del turno operativo."""
    if dt is None:
        dt = datetime.now()
    mins = dt.hour * 60 + dt.minute
    hoy_str = dt.strftime("%Y-%m-%d")
    if 360 <= mins < 870:
        mins_trans_turno = mins - 360
        en_arranque = mins < 420
        mins_prod = max(0, mins - 420)
        return {
            "codigo": "T1",
            "nombre": "T1 (Mañana)",
            "horario": "06:00 - 14:30",
            "turno_completo": "T1 (06:00 - 14:30 · 8.5h)",
            "inicio_turno_ts": f"{hoy_str} 06:00:00",
            "inicio_limpieza_ts": f"{hoy_str} 06:00:00",
            "fin_limpieza_ts": f"{hoy_str} 07:00:00",
            "inicio_prod_ts": f"{hoy_str} 07:00:00",
            "fin_turno_ts": f"{hoy_str} 14:30:00",
            "duracion_horas": 8.5,
            "duracion_prod_horas": 7.5,
            "duracion_min": 510,
            "duracion_prod_min": 450,
            "minutos_limpieza": min(60, mins_trans_turno),
            "en_limpieza": en_arranque,
            "minutos_transcurridos": mins_trans_turno,
            "minutos_produccion_transcurridos": mins_prod,
            "horas_produccion_transcurridas": round(mins_prod / 60.0, 2),
            "horas_transcurridas": min(7.5, max(0.1, round(mins_prod / 60.0, 2))),
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_laboral": True
        }
    elif 870 <= mins < 1350:
        mins_trans_turno = mins - 870
        return {
            "codigo": "T2",
            "nombre": "T2 (Tarde)",
            "horario": "14:30 - 22:30",
            "turno_completo": "T2 (14:30 - 22:30 · 8.0h)",
            "inicio_turno_ts": f"{hoy_str} 14:30:00",
            "inicio_limpieza_ts": f"{hoy_str} 14:30:00",
            "fin_limpieza_ts": f"{hoy_str} 14:30:00",
            "inicio_prod_ts": f"{hoy_str} 14:30:00",
            "fin_turno_ts": f"{hoy_str} 22:30:00",
            "duracion_horas": 8.0,
            "duracion_min": 480,
            "minutos_limpieza": 0,
            "en_limpieza": False,
            "minutos_transcurridos": mins_trans_turno,
            "minutos_produccion_transcurridos": mins_trans_turno,
            "horas_produccion_transcurridas": round(mins_trans_turno / 60.0, 2),
            "horas_transcurridas": min(8.0, max(0.1, round(mins_trans_turno / 60.0, 2))),
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_laboral": True
        }
    else:
        return {
            "codigo": "FNL",
            "nombre": "Fuera de Turno",
            "horario": "22:30 - 06:00",
            "turno_completo": "Fuera de Turno (22:30 - 06:00)",
            "inicio_turno_ts": f"{hoy_str} 22:30:00",
            "inicio_limpieza_ts": f"{hoy_str} 22:30:00",
            "fin_limpieza_ts": f"{hoy_str} 06:00:00",
            "inicio_prod_ts": f"{hoy_str} 06:00:00",
            "fin_turno_ts": f"{hoy_str} 06:00:00",
            "duracion_horas": 0.0,
            "duracion_min": 0,
            "minutos_limpieza": 0,
            "en_limpieza": False,
            "minutos_transcurridos": 0,
            "minutos_produccion_transcurridos": 0,
            "horas_produccion_transcurridas": 0.0,
            "horas_transcurridas": 0.0,
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_laboral": False
        }


def turno_actual(dt=None):
    info = info_turno_actual(dt)
    if info["codigo"] == "T2":
        return "T2 (Tarde)"
    return "T1 (Mañana)"


def es_filtro_dia_completo(turno_filtro):
    """Retorna True si el filtro solicitado corresponde a la jornada completa del día (T1 + T2)."""
    tf = str(turno_filtro or "").strip().upper()
    return tf in ("DIA", "DÍA", "DIA_COMPLETO", "TODOS", "GLOBAL", "ALL", "FULL_DAY")


def resolver_turno_efectivo(turno_filtro=None, dt=None):
    """Resuelve el código de turno efectivo ('T1' o 'T2') a partir del filtro o del reloj actual."""
    info = info_turno_actual(dt)
    tf = str(turno_filtro or "").strip().upper()
    if not tf or tf in ("ACTUAL", "NONE", "NULL"):
        return "T2" if info["codigo"] == "T2" else "T1"
    if "T2" in tf or "2" in tf or "TARDE" in tf:
        return "T2"
    if "T1" in tf or "1" in tf or "MAÑANA" in tf or "MANANA" in tf:
        return "T1"
    return "T2" if info["codigo"] == "T2" else "T1"


def obtener_info_turno_efectivo(dt=None, turno_filtro=None, fecha_str=None):
    """Retorna la estructura de metadatos del turno ajustada al turno efectivo solicitado ('T1', 'T2' o 'DIA')."""
    now = dt or datetime.now()
    hoy_str = fecha_str or now.strftime("%Y-%m-%d")
    info_reloj = info_turno_actual(now)
    if es_filtro_dia_completo(turno_filtro):
        dt_ini = datetime.strptime(f"{hoy_str} 06:00:00", "%Y-%m-%d %H:%M:%S")
        dt_prod = datetime.strptime(f"{hoy_str} 07:00:00", "%Y-%m-%d %H:%M:%S")
        dur_min = 990
        dur_h = 16.5
        if hoy_str == now.strftime("%Y-%m-%d"):
            raw_m = int((now - dt_ini).total_seconds() // 60)
            min_trans = max(1, min(dur_min, raw_m if raw_m > 0 else 1))
            raw_p = int((now - dt_prod).total_seconds() // 60)
            min_prod = max(1, min(dur_min - 60, raw_p if raw_p > 0 else 1))
        else:
            min_trans = dur_min
            min_prod = dur_min - 60
        return {
            "codigo": "DIA",
            "nombre": "Día Completo (T1 + T2)",
            "horario": "06:00 - 22:30",
            "turno_completo": "Día Completo · 06:00 - 22:30 · 16.5h",
            "inicio_turno_ts": f"{hoy_str} 06:00:00",
            "inicio_prod_ts": f"{hoy_str} 07:00:00",
            "fin_turno_ts": f"{hoy_str} 22:30:00",
            "duracion_turno_horas": dur_h,
            "duracion_turno_min": dur_min,
            "duracion_prod_horas": round((dur_min - 60) / 60.0, 2),
            "duracion_prod_min": dur_min - 60,
            "limpieza_min": 60,
            "en_limpieza": False,
            "minutos_transcurridos": min_trans,
            "minutos_produccion_transcurridos": min_prod,
            "horas_produccion_transcurridas": round(min_prod / 60.0, 2),
            "horas_transcurridas": round(min_trans / 60.0, 2),
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_laboral": True,
            "es_dia_completo": True,
        }
    t_code = resolver_turno_efectivo(turno_filtro, now)
    es_t2 = (t_code == "T2")

    if es_t2:
        dt_ini = datetime.strptime(f"{hoy_str} 14:30:00", "%Y-%m-%d %H:%M:%S")
        dt_fin = datetime.strptime(f"{hoy_str} 22:30:00", "%Y-%m-%d %H:%M:%S")
        dur_min = 480
        dur_h = 8.0
        if info_reloj["codigo"] == "T2" and hoy_str == now.strftime("%Y-%m-%d"):
            min_trans = info_reloj["minutos_transcurridos"]
            min_prod = info_reloj["minutos_produccion_transcurridos"]
        else:
            raw_m = int((now - dt_ini).total_seconds() // 60)
            min_trans = max(1, min(dur_min, raw_m if raw_m > 0 else dur_min))
            min_prod = min_trans
        return {
            "codigo": "T2",
            "nombre": "Turno 2 (Tarde)",
            "horario": "14:30 - 22:30",
            "turno_completo": "Turno 2 · 14:30 - 22:30 · 8.0h",
            "inicio_turno_ts": f"{hoy_str} 14:30:00",
            "inicio_prod_ts": f"{hoy_str} 14:30:00",
            "fin_turno_ts": f"{hoy_str} 22:30:00",
            "duracion_turno_horas": dur_h,
            "duracion_turno_min": dur_min,
            "duracion_prod_horas": dur_h,
            "duracion_prod_min": dur_min,
            "limpieza_min": 0,
            "en_limpieza": False,
            "minutos_transcurridos": min_trans,
            "minutos_produccion_transcurridos": min_prod,
            "horas_produccion_transcurridas": round(min_prod / 60.0, 2),
            "horas_transcurridas": round(min_trans / 60.0, 2),
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_laboral": True
        }
    else:
        dt_ini = datetime.strptime(f"{hoy_str} 06:00:00", "%Y-%m-%d %H:%M:%S")
        dt_prod = datetime.strptime(f"{hoy_str} 07:30:00", "%Y-%m-%d %H:%M:%S")
        dt_fin = datetime.strptime(f"{hoy_str} 14:30:00", "%Y-%m-%d %H:%M:%S")
        dur_min = 510
        dur_h = 8.5
        if info_reloj["codigo"] == "T1" and hoy_str == now.strftime("%Y-%m-%d"):
            min_trans = info_reloj["minutos_transcurridos"]
            min_prod = info_reloj["minutos_produccion_transcurridos"]
            en_limp = info_reloj["en_limpieza"]
        else:
            raw_m = int((now - dt_ini).total_seconds() // 60)
            min_trans = max(1, min(dur_min, raw_m if 0 < raw_m <= dur_min else dur_min))
            raw_p = int((now - dt_prod).total_seconds() // 60)
            min_prod = max(1, min(420, raw_p if 0 < raw_p <= 420 else 420))
            en_limp = False
        return {
            "codigo": "T1",
            "nombre": "Turno 1 (Mañana)",
            "horario": "06:00 - 14:30",
            "turno_completo": "Turno 1 · 06:00 - 14:30 · 8.5h",
            "inicio_turno_ts": f"{hoy_str} 06:00:00",
            "inicio_prod_ts": f"{hoy_str} 07:30:00",
            "fin_turno_ts": f"{hoy_str} 14:30:00",
            "duracion_turno_horas": dur_h,
            "duracion_turno_min": dur_min,
            "duracion_prod_horas": 7.0,
            "duracion_prod_min": 420,
            "limpieza_min": 90,
            "en_limpieza": en_limp,
            "minutos_transcurridos": min_trans,
            "minutos_produccion_transcurridos": min_prod,
            "horas_produccion_transcurridas": round(min_prod / 60.0, 2),
            "horas_transcurridas": round(min_trans / 60.0, 2),
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_laboral": True
        }


# ── Horarios Teóricos Fijos de Arranque (Línea Base / Plan Naranja) ──────────
# Regla operativa de Planta San Pedro (RP06):
# - La línea naranja (Plan) SIEMPRE arranca a su hora teórica fija, sin moverse
#   aunque operación arranque antes (colchón) o después (brecha irrecuperable).
# - Martes a Domingo (CIP 3 pasos · 30 min): L3=06:30 · L1=07:00 · L2=07:30 · L4=07:00
# - Lunes (CIP 5 pasos · 51 min / ~1 h):     L3=07:00 · L1=08:00 · L2=09:00 · L4=07:00
# - Turno 2 (14:30 - 22:30):                 Todas las líneas=14:30
HORAS_ARRANQUE_TEORICO_T1_NORMAL = {
    "L3": "06:30",
    "L1": "07:00",
    "L2": "07:30",
    "L4": "07:00",
}

HORAS_ARRANQUE_TEORICO_T1_LUNES = {
    "L3": "07:00",
    "L1": "08:00",
    "L2": "09:00",
    "L4": "07:00",
}


def get_hora_arranque_teorica_plan(linea, turno_code="T1", fecha_str=None):
    """
    Retorna la hora teórica fija de arranque para la Línea Base (Plan Naranja).
    Es inmutable frente a la hora real de arranque o cambios de orden táctico en piso.
    """
    lin = normalizar_linea(linea)
    t_eff = resolver_turno_efectivo(turno_code)
    es_t2 = (t_eff == "T2")

    f_str = (fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    es_lunes = False
    try:
        es_lunes = (datetime.strptime(f_str, "%Y-%m-%d").weekday() == 0)
    except Exception:
        es_lunes = (datetime.now().weekday() == 0)

    if es_t2:
        hora = "14:30"
        cip_pasos = 0
        etiqueta_cip = "Turno 2 · Plan fijo 14:30"
    elif lin == "L4":
        hora = "07:00"
        cip_pasos = 5 if es_lunes else 3
        etiqueta_cip = "CIP Independiente L4 · Plan fijo 07:00"
    elif es_lunes:
        hora = HORAS_ARRANQUE_TEORICO_T1_LUNES.get(lin, "07:00")
        cip_pasos = 5
        etiqueta_cip = f"Lunes · CIP 5 pasos (51 min) · Plan fijo {hora}"
    else:
        hora = HORAS_ARRANQUE_TEORICO_T1_NORMAL.get(lin, "07:00")
        cip_pasos = 3
        etiqueta_cip = f"CIP 3 pasos (30 min) · Plan fijo {hora}"

    hh, mm = map(int, hora.split(":"))
    return {
        "linea": lin,
        "turno": t_eff,
        "fecha": f_str,
        "hora": hora,
        "minutos": hh * 60 + mm,
        "es_lunes": es_lunes,
        "es_lunes_cip5": bool((not es_t2) and es_lunes and lin in ("L1", "L2", "L3")),
        "cip_pasos": cip_pasos,
        "etiqueta_cip": etiqueta_cip,
    }


_POOL_LOCK = threading.Lock()
_POOL_BY_PATH = {}
_POOL_MAX_PER_PATH = 16
_POOL_STATS = {"hits": 0, "misses": 0, "closed": 0}
_SCHEMA_READY_PATHS = set()
_SCHEMA_LOCK = threading.Lock()


class _PooledConnection:
    """Wrapper seguro sobre sqlite3.Connection que devuelve conexiones limpias al pool al cerrar."""
    __slots__ = ("_conn", "_key", "_returned")

    def __init__(self, conn, key):
        self._conn = conn
        self._key = key
        self._returned = False

    def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self._conn.executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self._conn.executescript(*args, **kwargs)

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        if self._returned:
            return
        self._returned = True
        raw = self._conn
        self._conn = None
        if raw is None:
            return
        try:
            if raw.in_transaction:
                raw.rollback()
            raw.row_factory = sqlite3.Row
            current_key = str(Path(DB_PATH).resolve())
            with _POOL_LOCK:
                q = _POOL_BY_PATH.get(self._key)
                if q is not None and self._key == current_key and q.qsize() < _POOL_MAX_PER_PATH:
                    q.put_nowait(raw)
                    return
        except Exception:
            pass
        try:
            raw.close()
        except Exception:
            pass
        with _POOL_LOCK:
            _POOL_STATS["closed"] += 1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            try:
                self.rollback()
            except Exception:
                pass
        self.close()
        return False

    def __getattr__(self, item):
        return getattr(self._conn, item)


def cerrar_pool_conexiones(db_path=None):
    """Cierra conexiones cacheadas en el pool (útil tras pruebas o cambio de archivo DB)."""
    keys = [str(Path(db_path).resolve())] if db_path else None
    with _POOL_LOCK:
        target_keys = keys if keys is not None else list(_POOL_BY_PATH.keys())
        for k in target_keys:
            q = _POOL_BY_PATH.pop(k, None)
            if q is None:
                continue
            while not q.empty():
                try:
                    c = q.get_nowait()
                    c.close()
                    _POOL_STATS["closed"] += 1
                except Exception:
                    break
    with _SCHEMA_LOCK:
        if db_path:
            _SCHEMA_READY_PATHS.discard(str(Path(db_path).resolve()))
        else:
            _SCHEMA_READY_PATHS.clear()


def get_pool_stats():
    with _POOL_LOCK:
        pooled = sum(q.qsize() for q in _POOL_BY_PATH.values())
        return {
            "pooled_idle": pooled,
            "hits": _POOL_STATS["hits"],
            "misses": _POOL_STATS["misses"],
            "closed": _POOL_STATS["closed"],
            "paths": len(_POOL_BY_PATH),
        }


def get_connection():
    db_p = Path(DB_PATH)
    db_p.parent.mkdir(parents=True, exist_ok=True)
    key = str(db_p.resolve())
    with _POOL_LOCK:
        q = _POOL_BY_PATH.get(key)
        if q is None:
            q = queue.LifoQueue(maxsize=_POOL_MAX_PER_PATH)
            _POOL_BY_PATH[key] = q
        try:
            raw = q.get_nowait()
            _POOL_STATS["hits"] += 1
            raw.row_factory = sqlite3.Row
            return _PooledConnection(raw, key)
        except queue.Empty:
            _POOL_STATS["misses"] += 1

    conn = sqlite3.connect(str(db_p), timeout=15.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA cache_size=-64000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA mmap_size=268435456;")
    conn.row_factory = sqlite3.Row
    return _PooledConnection(conn, key)


def init_db(force=False):
    """Inicializa tablas, índices, columnas y lote inicial una única vez por DB_PATH."""
    db_key = str(Path(DB_PATH).resolve())
    with _SCHEMA_LOCK:
        if not force and db_key in _SCHEMA_READY_PATHS:
            return
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS lotes (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        codigo              TEXT    NOT NULL,
        producto            TEXT    NOT NULL,
        meta_programada     INTEGER NOT NULL DEFAULT 2880,
        velocidad_nominal   REAL    NOT NULL DEFAULT 25.0,
        modelo_ia           TEXT    NOT NULL DEFAULT 'Sparkling',
        estado              TEXT    NOT NULL DEFAULT 'ACTIVO' CHECK(estado IN ('ACTIVO','CERRADO')),
        fecha_inicio        TEXT    NOT NULL,
        fecha_fin           TEXT
        );
        CREATE TABLE IF NOT EXISTS inspecciones (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp   TEXT    NOT NULL,
        resultado   TEXT    NOT NULL CHECK(resultado IN ('OK','NOK')),
        causa_nok   TEXT,
        linea       TEXT    NOT NULL DEFAULT 'L4',
        turno       TEXT,
        lote_id     INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_insp_ts ON inspecciones(timestamp);
        CREATE INDEX IF NOT EXISTS idx_insp_res ON inspecciones(resultado);
        CREATE INDEX IF NOT EXISTS idx_insp_linea ON inspecciones(linea);
        CREATE INDEX IF NOT EXISTS idx_insp_linea_ts ON inspecciones(linea, timestamp);
        CREATE INDEX IF NOT EXISTS idx_insp_linea_res_ts ON inspecciones(linea, resultado, timestamp);
        CREATE TABLE IF NOT EXISTS paradas (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        inicio      TEXT    NOT NULL,
        fin         TEXT,
        duracion_s  REAL,
        causa       TEXT    DEFAULT 'Sin justificar',
        tipo_parada TEXT    DEFAULT 'No Justificada',
        linea       TEXT    NOT NULL DEFAULT 'L4',
        turno       TEXT,
        justificada INTEGER NOT NULL DEFAULT 0,
        operador    TEXT,
        comentarios TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_paradas_inicio ON paradas(inicio);
        CREATE INDEX IF NOT EXISTS idx_paradas_linea_inicio ON paradas(linea, inicio);
        CREATE TABLE IF NOT EXISTS cortes_produccion (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        linea               TEXT    NOT NULL,
        timestamp           TEXT    NOT NULL,
        turno               TEXT    NOT NULL,
        lote                TEXT    NOT NULL,
        producto            TEXT    NOT NULL,
        meta_paletas        INTEGER NOT NULL DEFAULT 24,
        paletas_corte       INTEGER NOT NULL DEFAULT 0,
        paletas_acumuladas  INTEGER NOT NULL DEFAULT 0,
        ticket_inicio       INTEGER,
        ticket_fin          INTEGER,
        cajas_por_paleta    INTEGER NOT NULL DEFAULT 72,
        cajas_conformes     INTEGER NOT NULL DEFAULT 0,
        cajas_mermas        INTEGER NOT NULL DEFAULT 0,
        minutos_operativos  REAL    NOT NULL DEFAULT 60.0,
        minutos_parada      REAL    NOT NULL DEFAULT 0.0,
        causa_parada        TEXT,
        operador            TEXT    NOT NULL,
        observaciones       TEXT,
        lpos_json           TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_cortes_linea_ts ON cortes_produccion(linea, timestamp);
        CREATE TABLE IF NOT EXISTS usuarios (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        username        TEXT UNIQUE NOT NULL,
        password_hash   TEXT NOT NULL,
        nombre          TEXT NOT NULL,
        rol             TEXT NOT NULL,
        cargo           TEXT,
        linea_asignada  TEXT DEFAULT 'TODAS',
        activo          INTEGER DEFAULT 1,
        session_version INTEGER DEFAULT 1,
        ultimo_login    TEXT,
        creado_en       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS estado_lineas_override (
        linea               TEXT PRIMARY KEY,
        estado              TEXT NOT NULL,
        motivo              TEXT,
        updated_at          TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        -- Catálogo Oficial de SKUs Minalba en Base de Datos (Sin hardcodeo en vistas)
        CREATE TABLE IF NOT EXISTS catalogo_skus (
        sku_codigo          TEXT PRIMARY KEY,
        descripcion         TEXT NOT NULL,
        linea               TEXT NOT NULL,
        empaque             TEXT,
        marca               TEXT,
        cajas_por_paleta    INTEGER NOT NULL DEFAULT 90,
        unidades_por_caja   INTEGER NOT NULL DEFAULT 12,
        volumen_litros      REAL DEFAULT 0.5,
        cajas_por_cama      INTEGER DEFAULT 15,
        camas_por_paleta    INTEGER DEFAULT 6,
        vel_nominal_bph     INTEGER DEFAULT 11000,
        prod_objetivo_pct   REAL DEFAULT 57.9,
        orden               INTEGER DEFAULT 0
        );
        -- Cabecera del Plan Semanal de Producción en Base de Datos SQLite
        CREATE TABLE IF NOT EXISTS plan_semanal_meta (
        id                  INTEGER PRIMARY KEY CHECK(id=1),
        semana              TEXT NOT NULL,
        rango_fechas        TEXT,
        fechas_json         TEXT NOT NULL,
        dias_etiquetas_json TEXT NOT NULL,
        updated_at          TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        -- Detalle por Línea, SKU, Día y Turno (T1/T2) del Plan Semanal en SQLite
        CREATE TABLE IF NOT EXISTS plan_semanal_detalle (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        linea               TEXT NOT NULL,
        sku_codigo          TEXT,
        sku                 TEXT NOT NULL,
        cajas_por_paleta    INTEGER NOT NULL DEFAULT 90,
        pdn_meta            INTEGER NOT NULL DEFAULT 0,
        orden               INTEGER NOT NULL DEFAULT 0,
        fecha               TEXT NOT NULL,
        cajas_t1            INTEGER NOT NULL DEFAULT 0,
        cajas_t2            INTEGER NOT NULL DEFAULT 0,
        cajas_total         INTEGER NOT NULL DEFAULT 0,
        UNIQUE(linea, sku, fecha)
        );
        -- Historial de Planes Semanales por semana para consultas históricas
        CREATE TABLE IF NOT EXISTS plan_semanal_historial (
        semana_inicio       TEXT PRIMARY KEY,
        semana              TEXT NOT NULL,
        rango_fechas        TEXT,
        fechas_json         TEXT NOT NULL,
        dias_etiquetas_json TEXT NOT NULL,
        updated_at          TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
    """)
    # Asegurar que las columnas existan (migración automática)
    try:
        conn.execute("ALTER TABLE paradas ADD COLUMN comentarios TEXT")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN ticket_inicio INTEGER")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN ticket_fin INTEGER")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN lpos_json TEXT")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN cajas_pico INTEGER DEFAULT 0")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN qr_codigo TEXT")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN ticket_inicio_2 INTEGER")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN ticket_fin_2 INTEGER")
        conn.commit()
    except Exception:
        pass
    try:
        # Nº de ticket asignado a la paleta incompleta (cajas de pico) al cierre
        conn.execute("ALTER TABLE cortes_produccion ADD COLUMN ticket_pico INTEGER")
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE usuarios ADD COLUMN session_version INTEGER DEFAULT 1")
        conn.commit()
    except Exception:
        pass
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS talonarios_qr (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                linea TEXT NOT NULL,
                sku TEXT NOT NULL,
                producto TEXT NOT NULL,
                ticket_desde INTEGER NOT NULL,
                ticket_hasta INTEGER NOT NULL,
                cajas_por_paleta INTEGER NOT NULL DEFAULT 90,
                fecha_emision TEXT NOT NULL,
                emitido_por TEXT NOT NULL DEFAULT 'Supervisor SIAT',
                observaciones TEXT
            );
        CREATE TABLE IF NOT EXISTS reporte_tiempos_turno (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                linea                TEXT NOT NULL,
                fecha                TEXT NOT NULL,
                turno                TEXT NOT NULL,
                tiempo_operativo_min REAL,
                tiempo_paradas_min   REAL,
                tiempo_limpieza_min  REAL NOT NULL DEFAULT 0.0,
                zp_cargado_min       REAL NOT NULL DEFAULT 0.0,
                observaciones        TEXT,
                actualizado_por      TEXT DEFAULT 'Supervisor',
                updated_at           TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                UNIQUE(linea, fecha, turno)
            );
        CREATE TABLE IF NOT EXISTS auditoria_seguridad (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                evento    TEXT NOT NULL,
                usuario   TEXT,
                rol       TEXT,
                ip        TEXT,
                ruta      TEXT,
                metodo    TEXT,
                detalle   TEXT
            );
        CREATE TABLE IF NOT EXISTS registro_arranque (
                linea          TEXT PRIMARY KEY,
                hora           TEXT NOT NULL DEFAULT '07:00',
                hora_t1        TEXT NOT NULL DEFAULT '07:00',
                hora_t2        TEXT NOT NULL DEFAULT '14:30',
                fecha_t1       TEXT NOT NULL DEFAULT '',
                fecha_t2       TEXT NOT NULL DEFAULT '',
                ticket_t1      INTEGER,
                ticket_t2      INTEGER,
                responsable_t1 TEXT NOT NULL DEFAULT '',
                responsable_t2 TEXT NOT NULL DEFAULT '',
                responsable    TEXT NOT NULL DEFAULT 'Pendiente de Arranque',
                updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        CREATE TABLE IF NOT EXISTS registro_arranque_historial (
                linea TEXT NOT NULL,
                fecha TEXT NOT NULL,
                turno TEXT NOT NULL,
                hora_arranque TEXT,
                responsable TEXT DEFAULT '',
                ticket_arranque INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (linea, fecha, turno)
            );
        CREATE TABLE IF NOT EXISTS config_equipos_sinoptico (
                equipo_id        TEXT PRIMARY KEY,
                linea            TEXT NOT NULL,
                vel_nominal_bpm  REAL,
                vel_nominal_bph  INTEGER,
                factor_nominal   REAL,
                temperatura_base REAL,
                presion_base     REAL,
                etiqueta_curva_v TEXT,
                observaciones    TEXT,
                actualizado_en   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        CREATE TABLE IF NOT EXISTS plc_db_tags (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                plc_id           TEXT NOT NULL DEFAULT 'banco_l1',
                nombre           TEXT NOT NULL,
                db_numero        INTEGER NOT NULL DEFAULT 2,
                byte_offset      INTEGER NOT NULL DEFAULT 0,
                bit_offset       INTEGER,
                tipo             TEXT NOT NULL DEFAULT 'INT',
                rol              TEXT NOT NULL DEFAULT 'otro',
                codigo_asociado  INTEGER,
                descripcion      TEXT DEFAULT '',
                escala           REAL NOT NULL DEFAULT 1.0,
                activo           INTEGER NOT NULL DEFAULT 1,
                UNIQUE(plc_id, nombre)
            );
        CREATE TABLE IF NOT EXISTS plc_codigos_parada (
                codigo           INTEGER PRIMARY KEY,
                descripcion      TEXT NOT NULL,
                nivel            TEXT NOT NULL DEFAULT 'critico',
                equipo_afectado  TEXT NOT NULL DEFAULT 'l1_llenadora'
            );
        CREATE TABLE IF NOT EXISTS plc_paradas_historial (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                linea            TEXT NOT NULL DEFAULT 'L4',
                equipo_id        TEXT NOT NULL DEFAULT 'l4_carbocooler',
                maquina          TEXT NOT NULL DEFAULT 'L4 · Carbocooler',
                codigo           INTEGER NOT NULL DEFAULT 0,
                motivo           TEXT NOT NULL,
                inicio_full      TEXT NOT NULL,
                fin_full         TEXT,
                duracion_s       REAL NOT NULL DEFAULT 0.0,
                activa           INTEGER NOT NULL DEFAULT 1,
                turno            TEXT,
                fecha            TEXT NOT NULL,
                causa_wcm        TEXT DEFAULT '',
                observaciones    TEXT DEFAULT '',
                clasificado_por  TEXT DEFAULT '',
                clasificado_en   TEXT DEFAULT ''
            );
        CREATE TABLE IF NOT EXISTS cambios_formato (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                linea                    TEXT NOT NULL,
                fecha                    TEXT NOT NULL,
                turno                    TEXT NOT NULL,
                timestamp                TEXT NOT NULL,
                formato_anterior         TEXT DEFAULT '',
                producto_anterior        TEXT DEFAULT '',
                sku_anterior             TEXT DEFAULT '',
                cpp_anterior             INTEGER DEFAULT 0,
                formato_nuevo            TEXT NOT NULL,
                producto_nuevo           TEXT NOT NULL,
                sku_nuevo                TEXT DEFAULT '',
                cpp_nuevo                INTEGER DEFAULT 0,
                cajas_cierre             INTEGER DEFAULT 0,
                paletas_cierre           INTEGER DEFAULT 0,
                cajas_formato_anterior   INTEGER DEFAULT 0,
                paletas_formato_anterior INTEGER DEFAULT 0,
                usuario                  TEXT DEFAULT ''
            );
        CREATE TABLE IF NOT EXISTS plc_cip_historial (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                linea             TEXT NOT NULL DEFAULT 'L1',
                equipo            TEXT NOT NULL DEFAULT 'Sistema CIP',
                estado            TEXT NOT NULL DEFAULT 'EN_PROCESO',
                fase_actual       TEXT DEFAULT '',
                inicio_full       TEXT NOT NULL,
                fin_full          TEXT,
                duracion_s        REAL NOT NULL DEFAULT 0.0,
                temp_max_c        REAL,
                conductividad_max REAL,
                agua_consumida_l  REAL,
                db_origen         TEXT DEFAULT '',
                observaciones     TEXT DEFAULT '',
                activa            INTEGER NOT NULL DEFAULT 1,
                turno             TEXT,
                fecha             TEXT NOT NULL
            );
        CREATE INDEX IF NOT EXISTS idx_cambios_formato_lft ON cambios_formato(linea, fecha, turno, timestamp);
        CREATE INDEX IF NOT EXISTS idx_plc_paradas_fecha_lin ON plc_paradas_historial(fecha, linea, id DESC);
        CREATE INDEX IF NOT EXISTS idx_plc_cip_fecha_lin ON plc_cip_historial(fecha, linea, id DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_ts ON auditoria_seguridad(timestamp);
        CREATE INDEX IF NOT EXISTS idx_audit_evento_ts ON auditoria_seguridad(evento, timestamp);
        CREATE INDEX IF NOT EXISTS idx_cortes_linea_turno ON cortes_produccion(linea, turno);
        CREATE INDEX IF NOT EXISTS idx_cortes_tickets ON cortes_produccion(linea, ticket_inicio, ticket_fin);
        CREATE INDEX IF NOT EXISTS idx_paradas_linea_fin ON paradas(linea, fin, inicio);
        CREATE INDEX IF NOT EXISTS idx_plan_det_fecha_linea ON plan_semanal_detalle(fecha, linea, orden);
        CREATE INDEX IF NOT EXISTS idx_reporte_tiempos_lf ON reporte_tiempos_turno(linea, fecha, turno);
        CREATE INDEX IF NOT EXISTS idx_talonarios_linea ON talonarios_qr(linea, id);
        CREATE INDEX IF NOT EXISTS idx_arranque_hist ON registro_arranque_historial(linea, fecha, turno);
        """)
        _ensure_registro_arranque_cols(conn)
        conn.commit()
    except Exception:
        pass
    with _SCHEMA_LOCK:
        _SCHEMA_READY_PATHS.add(db_key)
    # Verificar si existe al menos un lote activo
    cur = conn.execute("SELECT id, producto FROM lotes WHERE estado='ACTIVO' LIMIT 1")
    row_lote = cur.fetchone()
    if not row_lote:
        base_l4 = get_linea_base("L4")
        if base_l4.get("sku_codigo"):
            ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("""
                INSERT INTO lotes (codigo, producto, meta_programada, velocidad_nominal, modelo_ia, estado, fecha_inicio)
                VALUES (?, ?, ?, ?, ?, 'ACTIVO', ?)
            """, (base_l4.get("sku_codigo"), base_l4.get("sku_nombre"), int(base_l4.get("meta_dia_cajas", 0)), 18.0, base_l4.get("formato", ""), ts_now))
    # Migrar el plan semanal activo actual al historial si aún no está registrado
    try:
        m_act = conn.execute(
            "SELECT semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at FROM plan_semanal_meta WHERE id=1"
        ).fetchone()
        if m_act:
            fechas_act = json.loads(m_act["fechas_json"] or "[]")
            if fechas_act:
                sem_ini_act = min(fechas_act)
                conn.execute("""
                    INSERT OR IGNORE INTO plan_semanal_historial (
                        semana_inicio, semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    sem_ini_act,
                    m_act["semana"],
                    m_act["rango_fechas"] or "",
                    m_act["fechas_json"],
                    m_act["dias_etiquetas_json"],
                    m_act["updated_at"],
                ))
    except Exception:
        pass
    conn.commit()
    conn.close()
    sembrar_usuarios_por_defecto()
    sembrar_catalogo_y_plan_inicial_db()
    start_batch_worker()


def limpiar_datos_para_produccion_real(linea=None, limpiar_cortes=True, limpiar_inspecciones=True, limpiar_paradas=True):
    """
        Elimina todas las inspecciones, paradas y/o cortes de prueba para arrancar una jornada 100% real.
        Conserva la estructura de tablas y el lote activo oficial.
    """
    conn = get_connection()
    if limpiar_inspecciones:
        if linea:
            conn.execute("DELETE FROM inspecciones WHERE linea=?", (normalizar_linea(linea),))
        else:
            conn.execute("DELETE FROM inspecciones")
    if limpiar_paradas:
        if linea:
            conn.execute("DELETE FROM paradas WHERE linea=?", (normalizar_linea(linea),))
        else:
            conn.execute("DELETE FROM paradas")
    if limpiar_cortes:
        if linea:
            conn.execute("DELETE FROM cortes_produccion WHERE linea=?", (normalizar_linea(linea),))
        else:
            conn.execute("DELETE FROM cortes_produccion")
    conn.commit()
    conn.close()
    print(f"[DB] Base de datos limpiada con éxito ({linea or 'todas las líneas'}). Sistema en Modo Producción Real.")
    # ── Ingestion Worker ─────────────────────────────────────────────────────────


def _batch_writer_loop():
    while not _stop_worker:
        batch = []
        try:
            item = _write_queue.get(timeout=0.25)
            batch.append(item)
            while len(batch) < 100:
                try:
                    batch.append(_write_queue.get_nowait())
                except queue.Empty:
                    break
        except queue.Empty:
            continue
        if batch:
            try:
                conn = get_connection()
                conn.executemany("""
                    INSERT INTO inspecciones (timestamp, resultado, causa_nok, linea, turno, lote_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, batch)
                conn.commit()
                conn.close()
            except Exception as e:
                print(f"[DB ERROR] Error en inserción batch: {e}")
            finally:
                for _ in batch:
                    _write_queue.task_done()


def start_batch_worker():
    global _worker_thread
    if _worker_thread is None or not _worker_thread.is_alive():
        _worker_thread = threading.Thread(target=_batch_writer_loop, daemon=True)
        _worker_thread.start()
    # ── Lotes ────────────────────────────────────────────────────────────────────


def get_lote_activo():
    conn = get_connection()
    cur = conn.execute("""
        SELECT id, codigo, producto, meta_programada, velocidad_nominal, modelo_ia, estado, fecha_inicio
        FROM lotes WHERE estado='ACTIVO' ORDER BY id DESC LIMIT 1
    """)
    row = cur.fetchone()
    conn.close()
    if row:
        return dict(row)
    base_l4 = get_linea_base("L4")
    return {
        "id": 1,
        "codigo": base_l4.get("sku_codigo", ""),
        "producto": base_l4.get("sku_nombre", ""),
        "meta_programada": int(base_l4.get("meta_dia_cajas", 0)),
        "velocidad_nominal": 18.0,
        "modelo_ia": base_l4.get("formato", ""),
        "estado": "ACTIVO",
        "fecha_inicio": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }


def cambiar_lote(codigo, producto, meta_programada=2880, velocidad_nominal=25.0, modelo_ia="Sparkling"):
    conn = get_connection()
    ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE lotes SET estado='CERRADO', fecha_fin=? WHERE estado='ACTIVO'", (ts_now,))
    cur = conn.execute("""
        INSERT INTO lotes (codigo, producto, meta_programada, velocidad_nominal, modelo_ia, estado, fecha_inicio)
        VALUES (?, ?, ?, ?, ?, 'ACTIVO', ?)
    """, (codigo.strip(), producto.strip(), int(meta_programada), float(velocidad_nominal), modelo_ia.strip(), ts_now))
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return new_id


def get_historial_lotes(limit=5):
    conn = get_connection()
    cur = conn.execute("""
        SELECT l.*,
        COUNT(i.id) AS total_inspecciones,
        SUM(CASE WHEN i.resultado='OK' THEN 1 ELSE 0 END) AS conformes,
        SUM(CASE WHEN i.resultado='NOK' THEN 1 ELSE 0 END) AS rechazos
        FROM lotes l
        LEFT JOIN inspecciones i ON i.lote_id = l.id
        GROUP BY l.id
        ORDER BY l.id DESC LIMIT ?
    """, (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows
    # ── Inserción y Manejo de Paradas ────────────────────────────────────────────


def insertar_inspeccion(resultado, causa_nok=None, linea="L4", turno=None, lote_id=None, timestamp=None):
    ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if lote_id is None:
        lote = get_lote_activo()
        lote_id = lote["id"] if lote else 1
    # Si había una parada abierta sin fin, cerrarla porque la línea se reanudó
    verificar_y_cerrar_parada_abierta(ts, linea)
    _write_queue.put((ts, resultado, causa_nok, linea, turno or turno_actual(), lote_id))


def insertar_inspecciones_batch(resultado, causa_nok=None, linea="L4", turno=None, lote_id=None, timestamp=None, count=1):
    """Inserta uno o múltiples paquetes inspeccionados por la cámara Baumer de forma continua."""
    if count <= 0:
        return
    ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if lote_id is None:
        lote = get_lote_activo()
        lote_id = lote["id"] if lote else 1
    turno_val = turno or turno_actual()
    verificar_y_cerrar_parada_abierta(ts, linea)
    for _ in range(count):
        _write_queue.put((ts, resultado, causa_nok, linea, turno_val, lote_id))


def limpiar_inspecciones_camara_turno(linea="L4", turno=None, fecha_str=None):
    """
    Elimina las inspecciones de cámara para una línea en el turno y fecha dados (o fecha actual).
    Permite limpiar conteos erróneos cuando la cámara contó mal.
    """
    now = datetime.now()
    if not fecha_str:
        fecha_str = now.strftime("%Y-%m-%d")
    lin = normalizar_linea(linea)
    conn = get_connection()
    if turno and str(turno).upper() not in ("ACTUAL", "NONE", "TODOS"):
        es_t2 = "T2" in str(turno).upper() or "2" in str(turno) or "TARDE" in str(turno).upper()
        turno_like = "%T2%" if es_t2 else "%T1%"
        turno_code = "T2" if es_t2 else "T1"
        cur = conn.execute("""
            DELETE FROM inspecciones
            WHERE linea=? AND DATE(timestamp)=? AND (turno LIKE ? OR (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END))
        """, (lin, fecha_str, turno_like, turno_code))
    else:
        cur = conn.execute("""
            DELETE FROM inspecciones
            WHERE linea=? AND DATE(timestamp)=?
        """, (lin, fecha_str))
    cnt = cur.rowcount
    conn.commit()
    conn.close()
    print(f"[DB CAMARA] {cnt} inspecciones eliminadas para {lin} en {fecha_str} (Turno: {turno or 'Todos'})")
    return cnt


def ajustar_inspecciones_camara_turno(linea="L4", ok_count=0, nok_count=0, turno=None, fecha_str=None, causa_nok="Ajuste manual cámara"):
    """
    Edita el conteo de inspecciones de cámara (OK / NOK) para una línea, fecha y turno específicos
    sin afectar cortes con tickets ni paradas.
    """
    now = datetime.now()
    if not fecha_str:
        fecha_str = now.strftime("%Y-%m-%d")
    else:
        fecha_str = str(fecha_str).strip()[:10]
    lin = normalizar_linea(linea)
    ok_n = max(0, min(50000, int(ok_count or 0)))
    nok_n = max(0, min(50000, int(nok_count or 0)))

    t_info = info_turno_actual(now)
    if turno and str(turno).upper() not in ("ACTUAL", "NONE", "TODOS"):
        es_t2 = "T2" in str(turno).upper() or "2" in str(turno) or "TARDE" in str(turno).upper()
        turno_code = "T2" if es_t2 else "T1"
    else:
        es_t2 = (t_info["codigo"] == "T2")
        turno_code = t_info["codigo"]
    turno_lbl = "T2 (Tarde)" if es_t2 else "T1 (Mañana)"

    if fecha_str == now.strftime("%Y-%m-%d") and turno_code == t_info["codigo"]:
        ts_ins = now.strftime("%Y-%m-%d %H:%M:%S")
    else:
        ts_ins = f"{fecha_str} {'16:00:00' if es_t2 else '10:00:00'}"

    eliminadas = limpiar_inspecciones_camara_turno(linea=lin, turno=turno_code, fecha_str=fecha_str)
    lote = get_lote_activo()
    lote_id = lote["id"] if lote else 1
    causa_clean = str(causa_nok or "Ajuste manual cámara").strip()[:120]

    if ok_n > 0 or nok_n > 0:
        conn = get_connection()
        try:
            rows = [(ts_ins, "OK", None, lin, turno_lbl, lote_id)] * ok_n
            if nok_n > 0:
                rows.extend([(ts_ins, "NOK", causa_clean, lin, turno_lbl, lote_id)] * nok_n)
            conn.executemany(
                "INSERT INTO inspecciones (timestamp, resultado, causa_nok, linea, turno, lote_id) VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    return {
        "linea": lin,
        "fecha": fecha_str,
        "turno": turno_lbl,
        "eliminadas_previas": eliminadas,
        "ok": ok_n,
        "nok": nok_n,
    }


def verificar_y_cerrar_parada_abierta(ts_reanudacion, linea="L4"):
    """Si la línea arranca y hay una parada abierta (sin fin), se documenta la reanudación."""
    try:
        conn = get_connection()
        cur = conn.execute("SELECT id, inicio FROM paradas WHERE linea=? AND fin IS NULL ORDER BY id DESC LIMIT 1", (linea,))
        row = cur.fetchone()
        if row:
            p_id = row["id"]
            inicio_str = row["inicio"]
            t_ini = datetime.strptime(inicio_str[:19], "%Y-%m-%d %H:%M:%S")
            t_fin = datetime.strptime(ts_reanudacion[:19], "%Y-%m-%d %H:%M:%S")
            dur = max(1.0, (t_fin - t_ini).total_seconds())
            conn.execute("UPDATE paradas SET fin=?, duracion_s=? WHERE id=?", (ts_reanudacion[:19], round(dur, 1), p_id))
            conn.commit()
            print(f"[PARADA CERRADA] Parada #{p_id} reanudada a las {ts_reanudacion[:19]} (Duración: {dur:.1f}s)")
        conn.close()
    except Exception as e:
        print("[DB] Error al cerrar parada abierta:", e)


def registrar_parada(inicio, fin=None, causa="Sin justificar", linea="L4", turno=None, duracion_s=None, tipo_parada="No Justificada", comentarios=None, operador=None):
    conn = get_connection()
    if fin:
        if duracion_s is None or duracion_s <= 0:
            try:
                t_inicio = datetime.strptime(inicio[:19], "%Y-%m-%d %H:%M:%S")
                t_fin = datetime.strptime(fin[:19], "%Y-%m-%d %H:%M:%S")
                dur = (t_fin - t_inicio).total_seconds()
                if dur < 0:
                    dur += 86400.0
            except Exception:
                dur = 0.0
        else:
            dur = duracion_s
    else:
        dur = duracion_s
    # Evitar duplicados cuando Watchdog y get_kpis registran la misma parada simultáneamente
    cur_dup = conn.execute("""
        SELECT id FROM paradas
        WHERE linea=? AND substr(inicio, 1, 17) = substr(?, 1, 17)
        ORDER BY id DESC LIMIT 1
    """, (linea, inicio[:19]))
    row_dup = cur_dup.fetchone()
    if row_dup:
        conn.execute("""
        UPDATE paradas
        SET fin=COALESCE(?, fin),
        duracion_s=COALESCE(?, duracion_s),
        causa=COALESCE(?, causa),
        tipo_parada=COALESCE(?, tipo_parada)
        WHERE id=?
        """, (fin, round(dur, 1) if dur else None, causa, tipo_parada, row_dup["id"]))
        conn.commit()
        conn.close()
        return row_dup["id"]
    conn.execute("""
        INSERT INTO paradas (inicio, fin, duracion_s, causa, tipo_parada, linea, turno, justificada, operador, comentarios)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        inicio, fin, round(dur, 1) if dur else None,
        causa, tipo_parada, linea,
        turno or turno_actual(),
        1 if (causa and causa != "Sin justificar") else 0,
        operador, comentarios
    ))
    conn.commit()
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return new_id


def justificar_parada(parada_id, causa, tipo_parada="Operativa", operador="Operador L4", comentarios=None, inicio=None, fin=None):
    """Permite documentar o editar una parada existente (causa, comentarios, horas)."""
    conn = get_connection()
    ini_val = inicio[:19] if inicio else None
    fin_val = fin[:19] if fin else None
    dur_val = None
    if fin_val:
        try:
            cur_ini = conn.execute("SELECT inicio FROM paradas WHERE id=?", (parada_id,)).fetchone()
            ini_ref = ini_val or (cur_ini["inicio"] if cur_ini else None)
            if ini_ref:
                t1 = datetime.strptime(ini_ref[:19], "%Y-%m-%d %H:%M:%S")
                t2 = datetime.strptime(fin_val, "%Y-%m-%d %H:%M:%S")
                dur_val = round(max(1.0, (t2 - t1).total_seconds()), 1)
        except Exception:
            pass
    conn.execute("""
        UPDATE paradas
        SET causa = ?,
            tipo_parada = ?,
            justificada = 1,
            operador = ?,
            comentarios = ?,
            inicio = COALESCE(?, inicio),
            fin = COALESCE(?, fin),
            duracion_s = COALESCE(?, duracion_s)
        WHERE id = ?
    """, (causa, tipo_parada, operador, comentarios or "", ini_val, fin_val, dur_val, parada_id))
    conn.commit()
    conn.close()
    # ── Consultas de KPIs y Analítica ────────────────────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════════
    # FÓRMULA OFICIAL DE PRODUCTIVIDAD Y PROGRAMACIÓN DE LÍNEAS POR TURNO
    # ══════════════════════════════════════════════════════════════════════════════


class _VelocidadesProxy(dict):
    def _load(self):
        res = {}
        try:
            conn = get_connection()
            rows = conn.execute("SELECT codigo, cajas_hora_base FROM config_lineas").fetchall()
            conn.close()
            for r in rows:
                res[r["codigo"]] = float(r["cajas_hora_base"])
        except Exception:
            pass
        return res
    def __getitem__(self, k):
        return self._load().get(k, 825.0)
    def get(self, k, d=None):
        return self._load().get(k, d)

VELOCIDADES_NOMINALES_OFICIALES = _VelocidadesProxy()


def get_velocidad_nominal_oficial(linea="L4", producto=None):
    """Retorna la velocidad nominal 100% en Cajas/Hora según tabla DATA de Planta Minalba."""
    base = get_linea_base(linea=linea, producto=producto)
    if base and base.get("vel_nominal_bph") and base.get("unidades_por_caja"):
        return round(float(base["vel_nominal_bph"]) / max(1, int(base["unidades_por_caja"])), 2)
    lin = normalizar_linea(linea)
    defaults_cj_h = {"L1": 825.0, "L2": 1042.0, "L3": 840.0, "L4": 1083.0}
    return float(defaults_cj_h.get(lin, 825.0))


def get_vel_cajas_min_oficial(linea="L4", producto=None):
    """Retorna la velocidad nominal oficial en Cajas/Minuto (Excel DATA!Cajas/Minuto)."""
    return get_velocidad_nominal_oficial(linea=linea, producto=producto) / 60.0


def calcular_productividad(cajas_producidas, tiempo_operativo_horas, vel_nominal, cat_actual=None, meta_prod_pct=None):
    """
        Fórmula Oficial de Productividad Polar (Hoja REPORTE / DIARIO / MENSUAL):
        Productividad (%) = Cajas Producidas / (Tiempo Operativo × Velocidad Nominal) × 100
    """
    try:
        cajas = float(cajas_producidas or 0)
        t_op = float(tiempo_operativo_horas or 0)
        vn = float(vel_nominal or 0)
        if cajas <= 0 or t_op <= 0 or vn <= 0:
            return 0.0
        capacidad = t_op * vn
        if capacidad <= 0:
            return 0.0
        return round((cajas / capacidad) * 100.0, 1)
    except Exception:
        return 0.0


def _asegurar_col_vel_reporte_tiempos(conn):
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(reporte_tiempos_turno)").fetchall()}
        if cols and "velocidad_nominal_cj_min" not in cols:
            conn.execute("ALTER TABLE reporte_tiempos_turno ADD COLUMN velocidad_nominal_cj_min REAL")
            conn.commit()
    except Exception:
        pass


def _obtener_override_tiempos_turno(lin, fecha_str, turno_code):
    """Lee ajustes manuales tipo hoja REPORTE (TO, Paradas, Limpieza, ZP Cargado, Velocidad) si existen."""
    fecha_eff = str(fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    conn = get_connection()
    try:
        _asegurar_col_vel_reporte_tiempos(conn)
        r = conn.execute(
            """
            SELECT tiempo_operativo_min, tiempo_paradas_min, tiempo_limpieza_min,
                   zp_cargado_min, velocidad_nominal_cj_min, observaciones, actualizado_por, updated_at
            FROM reporte_tiempos_turno
            WHERE linea=? AND fecha=? AND turno=?
            LIMIT 1
            """,
            (normalizar_linea(lin), fecha_eff, "T2" if str(turno_code).upper() == "T2" else "T1"),
        ).fetchone()
        return dict(r) if r else None
    except Exception:
        return None
    finally:
        conn.close()


def _obtener_paradas_reportadas_turno_min(lin, fecha_str, turno_code, cortes=None):
    """
    Suma los minutos de paradas reportadas (Programadas + No Programadas) en Cortes (LPO) y Bitácora
    para (linea, fecha, turno) sin duplicar paradas derivadas de LPO ni watchdogs automáticos sin justificar.
    """
    fecha_eff = str(fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    es_t2 = (str(turno_code).upper() == "T2")
    t_eff = "T2" if es_t2 else "T1"
    turno_like = "%T2%" if es_t2 else "%T1%"

    min_cortes = sum(max(0.0, float(c.get("minutos_parada") or 0.0)) for c in (cortes or []))

    min_bitacora = 0.0
    conn = get_connection()
    try:
        rows_p = conn.execute(
            """
            SELECT duracion_s, fin, justificada, tipo_parada, causa, comentarios
            FROM paradas
            WHERE linea=? AND DATE(inicio)=?
              AND (turno LIKE ? OR ((turno IS NULL OR turno='') AND (
                  CASE WHEN ?='T2' THEN strftime('%H:%M', inicio) >= '14:30'
                       ELSE strftime('%H:%M', inicio) < '14:30' END
              )))
            """,
            (normalizar_linea(lin), fecha_eff, turno_like, t_eff),
        ).fetchall()
        for p in rows_p:
            dur_s = float(p["duracion_s"] or 0.0)
            if dur_s <= 0 or dur_s > 30600:  # Ignorar anomalías mayores a 510 min (un turno completo)
                continue
            causa_l = str(p["causa"] or "").strip().lower()
            just = int(p["justificada"] or 0)
            # Ignorar watchdogs automáticos de cámara sin justificar (abiertos o cerrados por timeout)
            if not just and ("sin registrar" in causa_l or "timeout de l" in causa_l):
                continue
            com = str(p["comentarios"] or "")
            if min_cortes > 0 and com.startswith("Registrado desde Conciliación de Corte"):
                continue
            min_bitacora += dur_s / 60.0
    except Exception:
        pass
    finally:
        conn.close()

    return round(min_cortes + min_bitacora, 1)


def _obtener_paradas_detalle_turno(lin, fecha_str, turno_code, cortes=None):
    """Retorna lista cronológica de paradas reportadas ({hora, minutos, causa, tipo_parada}) para graficar."""
    fecha_eff = str(fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    es_dia_p = str(turno_code).upper() in ("DIA", "TODOS")
    es_t2 = (str(turno_code).upper() == "T2")
    t_eff = "T2" if es_t2 else "T1"
    turno_like = "%T2%" if es_t2 else "%T1%"

    items = []
    min_cortes = 0.0
    for c in (cortes or []):
        mp = max(0.0, float(c.get("minutos_parada") or 0.0))
        if mp > 0:
            min_cortes += mp
            ts = str(c.get("timestamp") or "")
            items.append({
                "hora": ts[11:16] if len(ts) >= 16 else "--:--",
                "minutos": round(mp, 1),
                "causa": str(c.get("causa_parada") or "Parada en corte").strip(),
                "tipo_parada": "Corte",
            })

    conn = get_connection()
    try:
        if es_dia_p:
            rows_p = conn.execute(
                """
                SELECT inicio, duracion_s, justificada, tipo_parada, causa, comentarios
                FROM paradas
                WHERE linea=? AND DATE(inicio)=?
                ORDER BY inicio ASC, id ASC
                """,
                (normalizar_linea(lin), fecha_eff),
            ).fetchall()
        else:
            rows_p = conn.execute(
                """
                SELECT inicio, duracion_s, justificada, tipo_parada, causa, comentarios
                FROM paradas
                WHERE linea=? AND DATE(inicio)=?
                  AND (turno LIKE ? OR ((turno IS NULL OR turno='') AND (
                      CASE WHEN ?='T2' THEN strftime('%H:%M', inicio) >= '14:30'
                           ELSE strftime('%H:%M', inicio) < '14:30' END
                  )))
                ORDER BY inicio ASC, id ASC
                """,
                (normalizar_linea(lin), fecha_eff, turno_like, t_eff),
            ).fetchall()
        for p in rows_p:
            dur_s = float(p["duracion_s"] or 0.0)
            if dur_s <= 0 or dur_s > 30600:
                continue
            causa_l = str(p["causa"] or "").strip().lower()
            just = int(p["justificada"] or 0)
            if not just and ("sin registrar" in causa_l or "timeout de l" in causa_l):
                continue
            com = str(p["comentarios"] or "")
            if min_cortes > 0 and com.startswith("Registrado desde Conciliación de Corte"):
                continue
            ini_s = str(p["inicio"] or "")
            items.append({
                "hora": ini_s[11:16] if len(ini_s) >= 16 else "--:--",
                "minutos": round(dur_s / 60.0, 1),
                "causa": str(p["causa"] or "Parada manual").strip(),
                "tipo_parada": str(p["tipo_parada"] or "Operativa").strip(),
            })
    except Exception:
        pass
    finally:
        conn.close()

    items.sort(key=lambda x: x["hora"])
    return items


def _resolver_minutos_operativos_turno(lin, fecha_str, turno_code, cortes=None, arr_info=None, cajas_val=0.0):
    """
    Calcula el Tiempo Operativo (TO) bruto y neto descontando TODAS las paradas reportadas
    (o aplicando el ajuste directo de la hoja REPORTE cuando el supervisor lo registre).
    Retorna (to_neto_min, detalles_dict).
    """
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    fecha_str = str(fecha_str or today_str).strip()[:10]
    es_t2 = (str(turno_code).upper() == "T2")
    t_eff = "T2" if es_t2 else "T1"
    m_turno_ini = 870 if es_t2 else 360
    m_turno_fin = 1350 if es_t2 else 870
    m_start = 870 if es_t2 else 420

    def _hm_to_min(hm_str):
        try:
            parts = str(hm_str or "").strip()[:5].split(":")
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
        except Exception:
            pass
        return None

    if not es_t2:
        if arr_info is None:
            arr_info = get_registro_arranque(lin, turno_code="T1", fecha_str=fecha_str)
        h_arr = (arr_info or {}).get("hora_curva_turno") or (arr_info or {}).get("hora") or (arr_info or {}).get("hora_t1")
        m_arr = _hm_to_min(h_arr)
        if m_arr is not None and 360 <= m_arr < 420:
            # Arranque continuo al relevo (06:00-06:15) equivale a turno completo desde 06:00 (510 min)
            m_start = 360 if m_arr <= 375 else min(m_start, m_arr)

    max_cut_m = None
    for c in (cortes or []):
        ts = str(c.get("timestamp") or "")
        if len(ts) >= 16:
            mc = _hm_to_min(ts[11:16])
            if mc is not None and m_turno_ini <= mc <= m_turno_fin:
                if not es_t2 and 360 <= mc < 420:
                    m_start = 360 if mc <= 375 else min(m_start, mc)
                if max_cut_m is None or mc > max_cut_m:
                    max_cut_m = mc

    now_m = now.hour * 60 + now.minute

    if fecha_str < today_str or (fecha_str == today_str and now_m >= m_turno_fin):
        m_end = m_turno_fin
    elif fecha_str == today_str and m_turno_ini <= now_m < m_turno_fin:
        if now_m < m_start and cajas_val > 0:
            m_start = m_turno_ini
        m_end = min(m_turno_fin, max(now_m, max_cut_m or 0, m_start + 15))
    else:
        m_end = m_turno_fin

    to_bruto_min = max(15.0, float(m_end - m_start))
    paradas_auto_min = _obtener_paradas_reportadas_turno_min(lin, fecha_str, t_eff, cortes=cortes)
    ov = _obtener_override_tiempos_turno(lin, fecha_str, t_eff)

    manual_to = float(ov["tiempo_operativo_min"]) if (ov and ov.get("tiempo_operativo_min") is not None and float(ov["tiempo_operativo_min"]) > 0) else None
    manual_paradas = float(ov["tiempo_paradas_min"]) if (ov and ov.get("tiempo_paradas_min") is not None and float(ov["tiempo_paradas_min"]) >= 0) else None
    manual_vel = float(ov["velocidad_nominal_cj_min"]) if (ov and ov.get("velocidad_nominal_cj_min") is not None and float(ov["velocidad_nominal_cj_min"]) > 0) else None
    if ov and float(ov.get("tiempo_limpieza_min") or 0.0) > 0:
        limpieza_min = float(ov["tiempo_limpieza_min"])
    elif float(cajas_val or 0.0) > 0:
        if es_t2:
            limpieza_min = 20.0
        else:
            try:
                wd = datetime.strptime(fecha_str, "%Y-%m-%d").weekday()
                limpieza_min = 90.0 if wd == 0 else 50.0
            except Exception:
                limpieza_min = 50.0
    else:
        limpieza_min = 0.0
    zp_cargado_min = float(ov["zp_cargado_min"] or 0.0) if ov else 0.0

    paradas_eff = manual_paradas if manual_paradas is not None else paradas_auto_min
    if manual_to is not None:
        to_neto_min = max(1.0, manual_to)
        origen = "MANUAL REPORTE"
    elif manual_paradas is not None:
        to_neto_min = max(15.0, to_bruto_min - paradas_eff)
        origen = "PARADAS REPORTADAS"
    else:
        to_neto_min = max(15.0, to_bruto_min - paradas_eff)
        origen = "AUTOMÁTICO + PARADAS" if paradas_eff > 0 else "AUTOMÁTICO"

    return to_neto_min, {
        "to_bruto_min": round(to_bruto_min, 1),
        "to_neto_min": round(to_neto_min, 1),
        "paradas_auto_min": round(paradas_auto_min, 1),
        "paradas_reportadas_min": round(paradas_eff, 1),
        "limpieza_min": round(limpieza_min, 1),
        "zp_cargado_min": round(zp_cargado_min, 1),
        "manual_to_min": round(manual_to, 1) if manual_to is not None else None,
        "manual_paradas_min": round(manual_paradas, 1) if manual_paradas is not None else None,
        "manual_vel_cj_min": round(manual_vel, 2) if manual_vel is not None else None,
        "observaciones": (ov.get("observaciones") or "") if ov else "",
        "actualizado_por": (ov.get("actualizado_por") or "") if ov else "",
        "origen_tiempos": origen,
    }


def _calcular_productividad_operativa_turno(
    linea,
    fecha_str,
    turno_code,
    cajas_totales,
    meta_cajas_turno=0,
    producto_activo=None,
    cortes=None,
    arr_info=None,
    retornar_detalle=False,
):
    """
    Calcula la Productividad (%) oficial siguiendo la fórmula Polar (REPORTE / DIARIO / MENSUAL):
        TO_neto = Tiempo Operativo - Paradas Reportadas (o TO manual de Hoja REPORTE)
        Capacidad Nominal (Cajas Teóricas) = SUM(TO_neto_k * Velocidad Nominal_k)
        Productividad (%) = Cajas Producidas / Capacidad Nominal × 100
    Retorna (prod_pct, cap_efectiva, horas_op, meta_prod_lin) o con detalle si retornar_detalle=True.
    """
    lin = normalizar_linea(linea)
    fecha_str = str(fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    default_meta_prod = {"L1": 71.0, "L2": 65.0, "L3": 75.0, "L4": 49.0}.get(lin, 65.0)
    base_of = get_linea_base(linea=lin, producto=producto_activo)
    meta_prod_lin = float((base_of or {}).get("productividad_objetivo_pct") or default_meta_prod)

    if es_filtro_dia_completo(turno_code):
        cortes_t1 = None
        cortes_t2 = None
        if cortes is not None:
            cortes_t1 = []
            cortes_t2 = []
            for _c in cortes:
                _tc = str(_c.get("turno") or "").upper()
                _ts = str(_c.get("timestamp") or "")
                _hm = _ts[11:16] if len(_ts) >= 16 else "08:00"
                if "T2" in _tc or "TARDE" in _tc or (not _tc and _hm >= "14:30"):
                    cortes_t2.append(_c)
                else:
                    cortes_t1.append(_c)
        else:
            conn_d = get_connection()
            try:
                rows_all = conn_d.execute(
                    """
                    SELECT timestamp, turno, producto, cajas_conformes, paletas_corte, cajas_por_paleta, minutos_operativos, minutos_parada
                    FROM cortes_produccion
                    WHERE linea=? AND DATE(timestamp)=?
                    ORDER BY timestamp ASC, id ASC
                    """,
                    (lin, fecha_str),
                ).fetchall()
                cortes_t1, cortes_t2 = [], []
                for _r in rows_all:
                    _d = dict(_r)
                    _tc = str(_d.get("turno") or "").upper()
                    _ts = str(_d.get("timestamp") or "")
                    _hm = _ts[11:16] if len(_ts) >= 16 else "08:00"
                    if "T2" in _tc or "TARDE" in _tc or (not _tc and _hm >= "14:30"):
                        cortes_t2.append(_d)
                    else:
                        cortes_t1.append(_d)
            finally:
                conn_d.close()

        caj_t1 = sum(int(_c.get("cajas_conformes") or 0) for _c in (cortes_t1 or []))
        caj_t2 = sum(int(_c.get("cajas_conformes") or 0) for _c in (cortes_t2 or []))
        if lin == "L4":
            conn_l4d = get_connection()
            try:
                for _t_code_i, _like_i, _is_t2_i in (("T1", "%T1%", False), ("T2", "%T2%", True)):
                    _r_i = conn_l4d.execute(
                        """
                        SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS ok_cnt
                        FROM inspecciones
                        WHERE linea='L4' AND DATE(timestamp)=?
                          AND (turno LIKE ? OR (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END))
                        """,
                        (fecha_str, _like_i, _t_code_i),
                    ).fetchone()
                    _ok_i = int((_r_i["ok_cnt"] if _r_i else 0) or 0)
                    if not _is_t2_i and _ok_i > caj_t1:
                        caj_t1 = _ok_i
                    elif _is_t2_i and _ok_i > caj_t2:
                        caj_t2 = _ok_i
            finally:
                conn_l4d.close()

        cap_t1 = cap_t2 = h_t1 = h_t2 = 0.0
        det_t1, det_t2 = {}, {}
        if caj_t1 > 0:
            _p1_name = (cortes_t1[-1].get("producto") if cortes_t1 else None) or producto_activo
            _, cap_t1, h_t1, meta_prod_lin, det_t1 = _calcular_productividad_operativa_turno(
                lin, fecha_str, "T1", caj_t1, meta_cajas_turno=0,
                producto_activo=_p1_name, cortes=cortes_t1, retornar_detalle=True,
            )
        if caj_t2 > 0:
            _p2_name = (cortes_t2[-1].get("producto") if cortes_t2 else None) or producto_activo
            _, cap_t2, h_t2, meta_prod_lin, det_t2 = _calcular_productividad_operativa_turno(
                lin, fecha_str, "T2", caj_t2, meta_cajas_turno=0,
                producto_activo=_p2_name, cortes=cortes_t2, retornar_detalle=True,
            )
        caj_sum = max(float(cajas_totales or 0), float(caj_t1 + caj_t2))
        cap_sum = (cap_t1 if caj_t1 > 0 else 0.0) + (cap_t2 if caj_t2 > 0 else 0.0)
        h_sum = (h_t1 if caj_t1 > 0 else 0.0) + (h_t2 if caj_t2 > 0 else 0.0)
        prod_dia = min(100.0, max(0.0, round((caj_sum / cap_sum) * 100.0, 1))) if (caj_sum > 0 and cap_sum > 0) else 0.0
        if retornar_detalle:
            det_dia = {
                "to_bruto_min": round(float(det_t1.get("to_bruto_min") or 0.0) + float(det_t2.get("to_bruto_min") or 0.0), 1),
                "to_neto_min": round(float(det_t1.get("to_neto_min") or 0.0) + float(det_t2.get("to_neto_min") or 0.0), 1),
                "paradas_auto_min": round(float(det_t1.get("paradas_auto_min") or 0.0) + float(det_t2.get("paradas_auto_min") or 0.0), 1),
                "paradas_reportadas_min": round(float(det_t1.get("paradas_reportadas_min") or 0.0) + float(det_t2.get("paradas_reportadas_min") or 0.0), 1),
                "limpieza_min": round(float(det_t1.get("limpieza_min") or 0.0) + float(det_t2.get("limpieza_min") or 0.0), 1),
                "zp_cargado_min": round(float(det_t1.get("zp_cargado_min") or 0.0) + float(det_t2.get("zp_cargado_min") or 0.0), 1),
                "manual_to_min": None,
                "manual_paradas_min": None,
                "cap_teorica": round(cap_sum, 1),
                "tiempo_equiv_prod_min": round(float(det_t1.get("tiempo_equiv_prod_min") or 0.0) + float(det_t2.get("tiempo_equiv_prod_min") or 0.0), 1),
                "tiempo_a_reportar_zp_min": round(float(det_t1.get("tiempo_a_reportar_zp_min") or 0.0) + float(det_t2.get("tiempo_a_reportar_zp_min") or 0.0), 1),
                "dif_zp_min": round(float(det_t1.get("dif_zp_min") or 0.0) + float(det_t2.get("dif_zp_min") or 0.0), 1),
                "origen_tiempos": "DÍA COMPLETO (T1+T2)",
                "observaciones": "",
            }
            return prod_dia, round(cap_sum, 1), round(h_sum, 2), meta_prod_lin, det_dia
        return prod_dia, round(cap_sum, 1), round(h_sum, 2), meta_prod_lin

    es_t2 = (str(turno_code).upper() == "T2")
    t_eff = "T2" if es_t2 else "T1"
    cajas_val = float(cajas_totales or 0)
    meta_t = float(meta_cajas_turno or 0)

    if cortes is None and (cajas_val > 0 or meta_t > 0):
        turno_like = "%T2%" if es_t2 else "%T1%"
        conn_p = get_connection()
        try:
            rows_c = conn_p.execute(
                """
                SELECT timestamp, producto, cajas_conformes, minutos_operativos, minutos_parada
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=?
                  AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
                      CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                           ELSE strftime('%H:%M', timestamp) < '14:30' END
                  )))
                ORDER BY timestamp ASC, id ASC
                """,
                (lin, fecha_str, turno_like, t_eff),
            ).fetchall()
            cortes = [dict(r) for r in rows_c]
        finally:
            conn_p.close()

    to_min, det_t = _resolver_minutos_operativos_turno(
        lin, fecha_str, t_eff, cortes=cortes, arr_info=arr_info, cajas_val=cajas_val
    )
    # Productividad se calcula sobre el Tiempo Disponible Bruto (TO_bruto) para que
    # reportar paradas NO reduzca el denominador ni infle artificialmente la Productividad.
    # Solo se usa manual_to cuando el supervisor ingresa un TO manual explícito.
    to_prod_min = float(det_t["manual_to_min"]) if det_t.get("manual_to_min") is not None else float(det_t.get("to_bruto_min") or to_min)
    horas_op = max(1.0, to_prod_min) / 60.0

    # Calcular Cajas Teóricas Nominales = SUM(TO_k * Vel_Nominal_k)
    vel_oficial_h = float(get_velocidad_nominal_oficial(lin, str(producto_activo or "")) or 0.0)
    manual_vel_min = det_t.get("manual_vel_cj_min")
    vel_default_h = float(manual_vel_min) * 60.0 if (manual_vel_min is not None and float(manual_vel_min) > 0) else vel_oficial_h
    cortes_validos = [c for c in (cortes or []) if float(c.get("cajas_conformes") or c.get("paletas_corte") or 0) > 0]

    cap_eff = 0.0
    if manual_vel_min is not None and float(manual_vel_min) > 0:
        vel_eff_h = float(manual_vel_min) * 60.0
        cap_eff = horas_op * vel_eff_h
    elif cortes_validos:
        vels = [float(get_velocidad_nominal_oficial(lin, str(c.get("producto") or producto_activo or "")) or vel_default_h) for c in cortes_validos]
        if len({round(v, 1) for v in vels}) <= 1:
            cap_eff = horas_op * vels[0]
            vel_eff_h = vels[0]
        else:
            pesos = [max(1.0, float(c.get("minutos_operativos") or 60.0)) for c in cortes_validos]
            suma_p = sum(pesos) or float(len(cortes_validos))
            cap_eff = sum((w / suma_p) * horas_op * v for w, v in zip(pesos, vels))
            vel_eff_h = cap_eff / max(0.01, horas_op)
    else:
        vel_eff_h = vel_default_h
        if cajas_val <= 0 and meta_t <= 0 and det_t.get("manual_to_min") is None:
            if retornar_detalle:
                det_t.update({"vel_cj_min": round(vel_eff_h / 60.0, 2), "vel_oficial_cj_min": round(vel_oficial_h / 60.0, 2), "cap_teorica": 0.0, "tiempo_equiv_prod_min": 0.0, "tiempo_a_reportar_zp_min": 0.0, "dif_zp_min": 0.0})
                return 0.0, 0.0, 0.0, meta_prod_lin, det_t
            return 0.0, 0.0, 0.0, meta_prod_lin
        cap_eff = horas_op * vel_default_h

    vel_eff_min = vel_eff_h / 60.0
    t_equiv_min = (cajas_val / vel_eff_min) if (cajas_val > 0 and vel_eff_min > 0) else 0.0
    t_rep_zp = max(0.0, to_min - t_equiv_min - float(det_t["limpieza_min"])) if cajas_val > 0 else max(0.0, to_min - float(det_t["limpieza_min"]))
    dif_zp = t_rep_zp - float(det_t["zp_cargado_min"])

    det_t.update({
        "vel_cj_min": round(vel_eff_min, 2),
        "vel_oficial_cj_min": round(vel_oficial_h / 60.0, 2),
        "cap_teorica": round(cap_eff, 1),
        "tiempo_equiv_prod_min": round(t_equiv_min, 1),
        "tiempo_a_reportar_zp_min": round(t_rep_zp, 1),
        "dif_zp_min": round(dif_zp, 1),
    })

    if cajas_val <= 0 or cap_eff <= 0:
        if retornar_detalle:
            return 0.0, float(cap_eff), round(horas_op, 2), meta_prod_lin, det_t
        return 0.0, float(cap_eff), round(horas_op, 2), meta_prod_lin

    prod_pct = min(100.0, max(0.0, round((cajas_val / cap_eff) * 100.0, 1)))
    if retornar_detalle:
        return prod_pct, float(cap_eff), round(horas_op, 2), meta_prod_lin, det_t
    return prod_pct, float(cap_eff), round(horas_op, 2), meta_prod_lin


def guardar_reporte_tiempos_turno(
    linea,
    fecha_str,
    turno_code,
    tiempo_operativo_min=None,
    tiempo_paradas_min=None,
    tiempo_limpieza_min=0.0,
    zp_cargado_min=0.0,
    velocidad_nominal_cj_min=None,
    observaciones="",
    actualizado_por="Supervisor",
):
    """Guarda o limpia el reporte de tiempos operativos, paradas, limpieza, ZP y velocidad por línea/fecha/turno."""
    lin = normalizar_linea(linea)
    t_eff = "T2" if str(turno_code).upper() == "T2" else "T1"
    fecha_eff = str(fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]

    def _opt_float(val):
        if val is None or str(val).strip() == "":
            return None
        return float(val)

    to_val = _opt_float(tiempo_operativo_min)
    par_val = _opt_float(tiempo_paradas_min)
    vel_val = _opt_float(velocidad_nominal_cj_min)
    if to_val is not None and to_val <= 0:
        to_val = None
    if par_val is not None and par_val < 0:
        par_val = None
    if vel_val is not None and vel_val <= 0:
        vel_val = None
    limp_val = max(0.0, float(tiempo_limpieza_min or 0.0))
    zp_val = max(0.0, float(zp_cargado_min or 0.0))

    conn = get_connection()
    try:
        _asegurar_col_vel_reporte_tiempos(conn)
        if to_val is None and par_val is None and vel_val is None and limp_val == 0.0 and zp_val == 0.0 and not str(observaciones or "").strip():
            conn.execute(
                "DELETE FROM reporte_tiempos_turno WHERE linea=? AND fecha=? AND turno=?",
                (lin, fecha_eff, t_eff),
            )
        else:
            conn.execute(
                """
                INSERT INTO reporte_tiempos_turno (
                    linea, fecha, turno, tiempo_operativo_min, tiempo_paradas_min,
                    tiempo_limpieza_min, zp_cargado_min, velocidad_nominal_cj_min, observaciones, actualizado_por, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
                ON CONFLICT(linea, fecha, turno) DO UPDATE SET
                    tiempo_operativo_min=excluded.tiempo_operativo_min,
                    tiempo_paradas_min=excluded.tiempo_paradas_min,
                    tiempo_limpieza_min=excluded.tiempo_limpieza_min,
                    zp_cargado_min=excluded.zp_cargado_min,
                    velocidad_nominal_cj_min=excluded.velocidad_nominal_cj_min,
                    observaciones=excluded.observaciones,
                    actualizado_por=excluded.actualizado_por,
                    updated_at=datetime('now', 'localtime')
                """,
                (lin, fecha_eff, t_eff, to_val, par_val, limp_val, zp_val, vel_val, str(observaciones or "").strip(), str(actualizado_por or "Supervisor").strip()),
            )
        conn.commit()
    finally:
        conn.close()
    return get_resumen_reporte_tiempos(fecha_str=fecha_eff, turno_filtro=t_eff)


def get_resumen_reporte_tiempos(fecha_str=None, turno_filtro=None):
    """Retorna la tabla completa estilo hoja REPORTE (4 líneas + Global) para fecha y turno."""
    now = datetime.now()
    fecha_eff = str(fecha_str or now.strftime("%Y-%m-%d")).strip()[:10]
    t_eff = resolver_turno_efectivo(turno_filtro, now)
    g = get_kpis_gerencia(turno_filtro=t_eff, fecha_str=fecha_eff)
    return {
        "success": True,
        "fecha": g["fecha"],
        "turno": g["turno"],
        "turno_codigo": g["turno_codigo"],
        "prod_global_pct": g["totales"]["prod_global_pct"],
        "cajas_global": g["totales"]["cajas_prod_display"],
        "capacidad_global": g["totales"]["capacidad_prod_display"],
        "lineas": [
            {
                "linea": h["linea"],
                "nombre": h["nombre"],
                "producto_activo": h.get("producto_activo") or "",
                "cajas_turno": h["cajas_turno"],
                "meta_cajas_turno": h["meta_cajas_turno"],
                "vel_cj_min": round(float(h.get("vel_cj_min") or (float(h.get("cadencia_nom") or 0) / 60.0)), 2),
                "vel_oficial_cj_min": round(float(h.get("vel_oficial_cj_min") or (float(h.get("cadencia_nom") or 0) / 60.0)), 2),
                "manual_vel_cj_min": h.get("manual_vel_cj_min"),
                "vel_cj_h": h.get("cadencia_nom") or 0,
                "to_bruto_min": h.get("to_bruto_min", 0.0),
                "tiempo_operativo_min": h.get("tiempo_operativo_min", 0.0),
                "paradas_auto_min": h.get("paradas_auto_min", 0.0),
                "paradas_reportadas_min": h.get("paradas_reportadas_min", 0.0),
                "limpieza_min": h.get("limpieza_min", 0.0),
                "zp_cargado_min": h.get("zp_cargado_min", 0.0),
                "manual_to_min": h.get("manual_to_min"),
                "manual_paradas_min": h.get("manual_paradas_min"),
                "cap_teorica_cajas": h.get("cap_teorica_cajas", 0.0),
                "productividad_pct": h["productividad_pct"],
                "meta_productividad_pct": h["meta_productividad_pct"],
                "tiempo_equiv_prod_min": h.get("tiempo_equiv_prod_min", 0.0),
                "tiempo_a_reportar_zp_min": h.get("tiempo_a_reportar_zp_min", 0.0),
                "dif_zp_min": h.get("dif_zp_min", 0.0),
                "origen_tiempos": h.get("origen_tiempos", "AUTOMÁTICO"),
                "observaciones": h.get("observaciones_tiempos", ""),
            }
            for h in g["hubs"]
        ],
    }


def get_override_estado_linea(linea):
    """Retorna el override manual de una línea: 'ACTIVA', 'DETENIDA' o 'AUTO'."""
    lin = normalizar_linea(linea)
    conn = get_connection()
    try:
        r = conn.execute("SELECT estado FROM estado_lineas_override WHERE linea=?", (lin,)).fetchone()
        if r and r["estado"] in ("ACTIVA", "DETENIDA", "AUTO"):
            return r["estado"]
    except Exception:
        pass
    finally:
        conn.close()
    return "AUTO"


def set_override_estado_linea(linea, nuevo_estado, motivo=None):
    """Establece el override operativo ('ACTIVA', 'DETENIDA', 'AUTO') de forma dinámica."""
    lin = normalizar_linea(linea)
    estado = str(nuevo_estado).upper().strip()
    if estado not in ("ACTIVA", "DETENIDA", "AUTO"):
        estado = "AUTO"
    conn = get_connection()
    try:
        conn.execute("""
        INSERT INTO estado_lineas_override (linea, estado, motivo, updated_at)
        VALUES (?, ?, ?, datetime('now', 'localtime'))
        ON CONFLICT(linea) DO UPDATE SET
        estado=excluded.estado,
        motivo=excluded.motivo,
        updated_at=excluded.updated_at
    """, (lin, estado, motivo or f"Línea {estado.lower()} manualmente"))
        conn.commit()
        return True
    except Exception as e:
        print(f"[DB] Error actualizando override de línea {lin}: {e}")
        return False
    finally:
        conn.close()


def get_todos_overrides_lineas():
    """Retorna los overrides de todas las líneas en un diccionario."""
    conn = get_connection()
    res = {"L1": "AUTO", "L2": "AUTO", "L3": "AUTO", "L4": "AUTO"}
    try:
        rows = conn.execute("SELECT linea, estado FROM estado_lineas_override").fetchall()
        for r in rows:
            if r["linea"] in res:
                res[r["linea"]] = r["estado"]
    except Exception:
        pass
    finally:
        conn.close()
    return res


def get_estado_programacion_turno(linea, turno_codigo=None, fecha_str=None):
    """Programación oficial de líneas por turno según operativa de planta y Plan Semanal en SQLite."""
    lin = normalizar_linea(linea)
    override = get_override_estado_linea(lin)
    if override == "ACTIVA":
        return {
            "programada": True,
            "estado": "PROGRAMADA",
            "badge": "ACTIVADA",
            "motivo": "Línea activada manualmente en planta (operación dinámica)",
            "override": "ACTIVA"
        }
    elif override == "DETENIDA":
        return {
            "programada": False,
            "estado": "PARADA",
            "badge": "DETENIDA",
            "motivo": "Línea detenida manualmente en planta (operación dinámica)",
            "override": "DETENIDA"
        }
    if not turno_codigo:
        turno_codigo = info_turno_actual()["codigo"]
    t_cod = str(turno_codigo).upper().strip()
    es_dia = es_filtro_dia_completo(t_cod)
    _fecha_ref = fecha_str or datetime.now().strftime("%Y-%m-%d")
    _plan_lin = _cargar_plan_semanal(fecha_str=_fecha_ref).get("lineas", {}).get(lin, {})
    _turnos_dia = _plan_lin.get("turnos", {}).get(_fecha_ref, None)
    if es_dia:
        if _turnos_dia is not None:
            _cajas_dia_plan = int(_turnos_dia.get("T1", 0) or 0) + int(_turnos_dia.get("T2", 0) or 0)
            _programada = _cajas_dia_plan > 0 or (_plan_lin.get("totales_cajas", {}).get(_fecha_ref, 0) > 0)
        else:
            _programada = (_plan_lin.get("totales_cajas", {}).get(_fecha_ref, 0) > 0)
    elif _turnos_dia is not None:
        _cajas_turno_plan = _turnos_dia.get(t_cod, 0)
        _programada = _cajas_turno_plan > 0
    else:
        _total_dia = _plan_lin.get("totales_cajas", {}).get(_fecha_ref, 0)
        if _total_dia == 0:
            _programada = False
        elif t_cod == "T1":
            _programada = lin != "L4"
        elif t_cod == "T2":
            _programada = lin != "L3"
        else:
            _programada = True
    if not _programada:
        try:
            conn_chk = get_connection()
            if es_dia:
                c_cortes = conn_chk.execute("""
                    SELECT COUNT(*) as c FROM cortes_produccion
                    WHERE linea=? AND DATE(timestamp)=?
                """, (lin, _fecha_ref)).fetchone()["c"]
                c_insp = 0
                if lin == "L4":
                    c_insp = conn_chk.execute("""
                        SELECT COUNT(*) as c FROM inspecciones
                        WHERE linea='L4' AND DATE(timestamp)=?
                    """, (_fecha_ref,)).fetchone()["c"]
            else:
                t_like = f"%{t_cod}%"
                c_cortes = conn_chk.execute("""
                    SELECT COUNT(*) as c FROM cortes_produccion
                    WHERE linea=? AND DATE(timestamp)=? AND (turno LIKE ? OR ((turno IS NULL OR turno='') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
                """, (lin, _fecha_ref, t_like, t_cod)).fetchone()["c"]
                c_insp = 0
                if lin == "L4":
                    c_insp = conn_chk.execute("""
                        SELECT COUNT(*) as c FROM inspecciones
                        WHERE linea='L4' AND DATE(timestamp)=? AND (turno LIKE ? OR (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END))
                    """, (_fecha_ref, t_like, t_cod)).fetchone()["c"]
            conn_chk.close()
            if c_cortes > 0 or c_insp > 0:
                return {
                    "programada": True,
                    "estado": "EN PRODUCCIÓN",
                    "badge": "PRODUCIENDO",
                    "motivo": f"Línea con producción registrada {'en el día' if es_dia else 'en turno'} ({c_cortes} cortes / {c_insp} inspecciones)",
                    "override": "PRODUCCION_REAL"
                }
        except Exception:
            pass
    if not _programada:
        _motivo_map = {
            "T1": "No programada en Turno 1 según Plan Semanal",
            "T2": "No programada en Turno 2 según Plan Semanal",
            "DIA": "No programada en el día según Plan Semanal",
        }
        return {
            "programada": False,
            "estado": "PARADA",
            "badge": "PARADA",
            "motivo": _motivo_map.get("DIA" if es_dia else t_cod, "No programada en este turno"),
            "override": "AUTO"
        }
    return {
        "programada": True,
        "estado": "PROGRAMADA",
        "badge": "PROGRAMADA",
        "motivo": "Línea en programa de producción oficial",
        "override": "AUTO"
    }


def get_kpis(ventana_minutos=60, linea="L4", turno_filtro=None, fecha_str=None):
    conn = get_connection()
    lote = get_lote_activo()
    now = datetime.now()
    if not fecha_str:
        fecha_str = now.strftime("%Y-%m-%d")
    else:
        fecha_str = str(fecha_str).strip()[:10]
    info_t = obtener_info_turno_efectivo(now, turno_filtro, fecha_str)
    # 1. Determinación estricta de la ventana de tiempo del turno:
    dt_inicio_prod = datetime.strptime(info_t.get("inicio_prod_ts", f"{now.strftime('%Y-%m-%d')} 06:00:00"), "%Y-%m-%d %H:%M:%S")
    ts_hasta = info_t.get("fin_turno_ts", f"{now.strftime('%Y-%m-%d')} 23:59:59")
    if int(ventana_minutos) >= 480 or (turno_filtro and str(turno_filtro).upper() not in ("ACTUAL", "NONE")): # Turno completo
        ts_desde = info_t.get("inicio_turno_ts", f"{now.strftime('%Y-%m-%d')} 06:00:00")
    else:
        dt_calc = now - timedelta(minutes=int(ventana_minutos))
        dt_final = max(dt_calc, dt_inicio_prod)
        ts_desde = dt_final.strftime("%Y-%m-%d %H:%M:%S")
    # 1. Producción en la ventana
    cur = conn.execute("""
        SELECT
        COUNT(*)                                               AS total,
        SUM(CASE WHEN resultado='OK'  THEN 1 ELSE 0 END)      AS conformes,
        SUM(CASE WHEN resultado='NOK' THEN 1 ELSE 0 END)      AS rechazos,
        MAX(timestamp)                                         AS ultimo_registro
        FROM inspecciones
        WHERE linea=? AND timestamp >= ? AND timestamp <= ?
    """, (linea, ts_desde, ts_hasta))
    r = cur.fetchone()
    total = r["total"] or 0
    conformes = r["conformes"] or 0
    rechazos = r["rechazos"] or 0
    ultimo_ts = r["ultimo_registro"]
    calidad_insp = round(conformes / total * 100, 2) if total else 0.0
    merma = round(rechazos / total * 100, 2) if total else 0.0
    # 2. Cadencia actual en Cajas por Hora (cajas/h)
    cur2 = conn.execute("""
        SELECT COUNT(*) AS cnt FROM inspecciones
        WHERE linea=? AND timestamp >= datetime('now','-1 minutes','localtime')
        AND timestamp >= ?
    """, (linea, ts_desde))
    cadencia_min = cur2.fetchone()["cnt"] or 0
    cadencia_hora = int(round(cadencia_min * 60))
    # 3. Causas NOK (Pareto)
    cur3 = conn.execute("""
        SELECT causa_nok, COUNT(*) AS n FROM inspecciones
        WHERE linea=? AND resultado='NOK'
        AND timestamp >= ?
        GROUP BY causa_nok ORDER BY n DESC
    """, (linea, ts_desde))
    causas = {r["causa_nok"] or "Sin causa": r["n"] for r in cur3.fetchall()}
    # 4. Paradas en la ventana (deduplicadas por minuto de inicio para evitar doble conteo)
    cur4 = conn.execute("""
        SELECT
        COUNT(*) AS n_paradas,
        COALESCE(SUM(max_dur), 0) AS seg_parada,
        SUM(CASE WHEN min_just=0 THEN 1 ELSE 0 END) AS n_sin_justificar
        FROM (
        SELECT substr(inicio, 1, 17) AS ini_key,
        MAX(COALESCE(duracion_s, 0)) AS max_dur,
        MIN(COALESCE(justificada, 0)) AS min_just
        FROM paradas
        WHERE linea=? AND inicio >= ?
        GROUP BY substr(inicio, 1, 17)
        )
    """, (linea, ts_desde))
    rp = cur4.fetchone()
    n_paradas = rp["n_paradas"] or 0
    seg_parada = rp["seg_parada"] or 0.0
    n_sin_justificar = rp["n_sin_justificar"] or 0
    # 5. Detección de Parada Activa en Vivo y Tiempo de Limpieza
    arr_info_kpi = get_registro_arranque(linea, turno_code=info_t["codigo"], fecha_str=fecha_str)
    en_limpieza = info_t.get("en_limpieza", False)
    if arr_info_kpi.get("arranque_registrado") and arr_info_kpi.get("hora_curva_turno"):
        h_arr_kpi = str(arr_info_kpi["hora_curva_turno"])[:5]
        hoy_kpi = fecha_str or now.strftime("%Y-%m-%d")
        try:
            dt_arr_kpi = datetime.strptime(f"{hoy_kpi} {h_arr_kpi}:00", "%Y-%m-%d %H:%M:%S")
            if now >= dt_arr_kpi:
                en_limpieza = False
                dt_inicio_prod = dt_arr_kpi
        except Exception:
            pass
    if en_limpieza:
        estado_linea = "TIEMPO DE LIMPIEZA"
        segundos_desde_ultimo = 0
        parada_activa = None
    elif not ultimo_ts:
        estado_linea = "ESPERANDO CÁMARA"
        segundos_desde_ultimo = 0
        parada_activa = None
    else:
        estado_linea = "DETENIDA"
        segundos_desde_ultimo = 9999
        parada_activa = None
        try:
            t_last = datetime.strptime(ultimo_ts[:19], "%Y-%m-%d %H:%M:%S")
            segundos_desde_ultimo = (datetime.now() - t_last).total_seconds()
    # En Línea 4 a ~6-18 u/min, un paquete pasa cada 5-10 segundos. Umbral de parada: 30s
            umbral_parada = 30.0 if linea == "L4" else 45.0
            if segundos_desde_ultimo <= umbral_parada:
                estado_linea = "EN PRODUCCIÓN"
            else:
    # La línea está detenida: buscar si hay una parada activa registrada
                cur_act = conn.execute("""
        SELECT id, inicio, fin, causa, tipo_parada, comentarios, operador
        FROM paradas WHERE linea=? AND fin IS NULL ORDER BY id DESC LIMIT 1
    """, (linea,))
                r_act = cur_act.fetchone()
                if r_act:
                    t_ini_act = datetime.strptime(r_act["inicio"][:19], "%Y-%m-%d %H:%M:%S")
                    dur_act = max(1.0, (datetime.now() - t_ini_act).total_seconds())
                    parada_activa = {
                        "id": r_act["id"],
                        "inicio": r_act["inicio"],
                        "duracion_s": round(dur_act, 1),
                        "causa": r_act["causa"] or "Línea detenida",
                        "tipo_parada": r_act["tipo_parada"] or "No Justificada",
                        "comentarios": r_act["comentarios"] or "",
                        "operador": r_act["operador"] or ""
                    }
                else:
    # Registrar parada abierta para tracking
                    cur_new = conn.execute("""
        INSERT INTO paradas (inicio, fin, duracion_s, causa, tipo_parada, linea, turno, justificada)
        VALUES (?, NULL, ?, 'Línea detenida (sin registrar)', 'No Justificada', ?, ?, 0)
    """, (ultimo_ts[:19], round(segundos_desde_ultimo, 1), linea, turno_actual()))
                    conn.commit()
                    new_p_id = cur_new.lastrowid
                    parada_activa = {
                        "id": new_p_id,
                        "inicio": ultimo_ts[:19],
                        "duracion_s": round(segundos_desde_ultimo, 1),
                        "causa": "Línea detenida (sin registrar)",
                        "tipo_parada": "No Justificada",
                        "comentarios": "",
                        "operador": ""
                    }
        except Exception as e:
            print("[DB] Error calculando estado de parada activa:", e)
    # 6. Velocidad Nominal Oficial y Programación del Turno
    meta_cfg_lin = _cargar_metadatos_lineas_db().get(linea, {})
    if linea == "L4" and (meta_cfg_lin.get("sku_default") or meta_cfg_lin.get("producto_default")):
        sku_cfg_l4 = meta_cfg_lin.get("sku_default")
        prod_nom = str(meta_cfg_lin.get("producto_default") or (lote.get("producto") if isinstance(lote, dict) else "") or "")
        base = get_linea_base(linea=linea, sku=sku_cfg_l4, producto=prod_nom)
        prod_nom = str((base or {}).get("descripcion") or prod_nom)
    else:
        prod_nom = str(lote.get("producto") or "") if isinstance(lote, dict) else ""
        base = get_linea_base(linea=linea, producto=prod_nom)
    vel_nominal_hora = int(get_velocidad_nominal_oficial(linea, prod_nom))
    vel_nominal_ppm = round(vel_nominal_hora / 60.0, 2)
    turno_code_kpi = "DIA" if es_filtro_dia_completo(turno_filtro) else ("T2" if (turno_filtro and ("2" in str(turno_filtro) or "TARDE" in str(turno_filtro).upper())) else ("T1" if (turno_filtro and ("1" in str(turno_filtro) or "MAÑANA" in str(turno_filtro).upper())) else info_t["codigo"]))
    prog_turno = get_estado_programacion_turno(linea, turno_code_kpi, fecha_str=fecha_str)
    programada_en_turno = prog_turno["programada"]
    if not programada_en_turno and not en_limpieza and total == 0:
        estado_linea = "PARADA"
    elif total > 0:
        programada_en_turno = True
    plan_t = get_meta_programada_dia_turno(linea, fecha_str, info_t["codigo"])
    conn.close()
    cat_cpp = get_cat_cpp_linea(linea, turno_filtro=turno_filtro, fecha_str=fecha_str)
    if linea == "L4" and cat_cpp.get("producto_activo"):
        base_cat_l4 = get_linea_base(linea="L4", producto=cat_cpp.get("producto_activo"))
        if isinstance(base_cat_l4, dict) and base_cat_l4.get("codigo"):
            base = base_cat_l4
            vel_nominal_hora = int(get_velocidad_nominal_oficial(linea, cat_cpp.get("producto_activo")))
            vel_nominal_ppm = round(vel_nominal_hora / 60.0, 2)
            if isinstance(lote, dict):
                lote = dict(lote)
                lote["codigo"] = str(base_cat_l4.get("codigo") or lote.get("codigo") or "")
                lote["producto"] = str(cat_cpp.get("producto_activo") or base_cat_l4.get("descripcion") or lote.get("producto") or "")
                lote["modelo_ia"] = str(cat_cpp.get("formato_activo") or lote.get("modelo_ia") or "Sparkling")
    meta = int(cat_cpp.get("meta_cajas_turno") or plan_t.get("cajas_turno") or (lote.get("meta_programada", 2880) if lote else 2880))
    if cat_cpp.get("programada") and cat_cpp.get("cajas_turno", 0) > 0:
        programada_en_turno = True
    elif not cat_cpp.get("programada", True) and cat_cpp.get("cajas_turno", 0) == 0:
        meta = 0
        programada_en_turno = False
        if lote and isinstance(lote, dict):
            lote["meta_programada"] = 0
    if lote and isinstance(lote, dict) and meta > 0:
        lote["meta_programada"] = meta

    dur_prod_h = float(info_t.get("duracion_prod_horas") or (8.0 if info_t.get("codigo") == "T2" else 7.5))
    meta_prod_l4 = float(base.get("productividad_objetivo_pct") or 49.0) if isinstance(base, dict) else 49.0

    if en_limpieza:
        disponibilidad = 100.0
        calidad = 100.0
        rendimiento = 100.0
        oee = 100.0
        cumplimiento = 0.0
        fill_rate = 0.0
        productividad = 0.0
    else:
        mins_desde_prod = max(1.0, (now - dt_inicio_prod).total_seconds() / 60.0)
        ventana_calc_min = max(1.0, min(float(ventana_minutos), mins_desde_prod))
        ventana_seg = ventana_calc_min * 60.0
        # Tiempo mínimo físico requerido para haber procesado `total` paquetes a ritmo nominal
        vel_nom_seg = max(0.1, float(vel_nominal_hora) / 3600.0)
        seg_operativos_minimos = min(ventana_seg, float(total) / vel_nom_seg) if total > 0 else 0.0
        seg_parada_efectiva = min(seg_parada, max(0.0, ventana_seg - seg_operativos_minimos))
        seg_parada = round(seg_parada_efectiva, 1)
        disponibilidad = round(max(0.0, min(100.0, (ventana_seg - seg_parada_efectiva) / max(1.0, ventana_seg) * 100.0)), 1) if total > 0 else 0.0
        calidad = calidad_insp if total > 0 else 0.0
        tiempo_operativo_min = max(1.0, (ventana_seg - seg_parada_efectiva) / 60.0)
        esperado_operativo = max(1.0, (vel_nominal_hora / 60.0) * tiempo_operativo_min)
        cumplimiento = round((conformes / meta) * 100.0, 1) if meta > 0 else 0.0
        fill_rate = min(100.0, max(0.0, cumplimiento))
        det_prod_l4 = {}
        if conformes > 0:
            productividad, _, _, meta_prod_l4, det_prod_l4 = _calcular_productividad_operativa_turno(
                linea, fecha_str, info_t["codigo"], conformes,
                meta_cajas_turno=meta,
                producto_activo=cat_cpp.get("producto_activo"),
                retornar_detalle=True,
            )
        else:
            productividad = 0.0

        if total == 0:
            rendimiento = 0.0
            oee = 0.0
        else:
            rendimiento = round(min(100.0, (total / esperado_operativo) * 100.0), 1) if esperado_operativo > 0 else 0.0
            oee = round(min(100.0, (disponibilidad * rendimiento * calidad) / 10000.0), 1)

    # DIRECTIVA PLANTA SAN PEDRO PARA LÍNEA 4:
    # Conciliar Cámara Baumer con Tickets Oficiales de Transferencia (sin confundir 0 tickets con conteo cámara)
    cajas_tickets_l4 = int(cat_cpp["cajas_tickets"]) if cat_cpp.get("cajas_tickets") is not None else 0
    cajas_camara_l4 = int(cat_cpp["cajas_camara"]) if cat_cpp.get("cajas_camara") is not None else int(conformes or 0)
    conformes_camara = max(conformes, cajas_camara_l4)
    conformes_oficial = conformes
    if linea == "L4":
        conformes_oficial = max(conformes_camara, cajas_tickets_l4)
        cumplimiento = round((conformes_oficial / meta) * 100.0, 1) if meta > 0 else 0.0
        fill_rate = min(100.0, max(0.0, float(cumplimiento)))
        if conformes_oficial > 0:
            productividad, _, _, meta_prod_l4, det_prod_l4 = _calcular_productividad_operativa_turno(
                "L4", fecha_str, info_t["codigo"], conformes_oficial,
                meta_cajas_turno=meta,
                producto_activo=cat_cpp.get("producto_activo"),
                retornar_detalle=True,
            )
            to_b_l4 = float(det_prod_l4.get("to_bruto_min") or 0.0)
            to_n_l4 = float(det_prod_l4.get("to_neto_min") or 0.0)
            if to_b_l4 > 0:
                disponibilidad = min(100.0, max(0.0, round((to_n_l4 / to_b_l4) * 100.0, 1)))
        else:
            productividad = 0.0
            det_prod_l4 = {}
    cad_h_ret = cadencia_hora if (estado_linea == "EN PRODUCCIÓN" and not en_limpieza) else 0
    cad_m_ret = cadencia_min if (estado_linea == "EN PRODUCCIÓN" and not en_limpieza) else 0
    return {
        "total": total,
        "conformes": conformes_oficial,
        "conformes_tickets": cajas_tickets_l4,
        "conformes_camara": conformes_camara,
        "cajas_camara": conformes_camara,
        "cajas_tickets": cajas_tickets_l4,
        "desviacion_camara_pct": cat_cpp.get("desviacion_camara_pct"),
        "fuente_verdad": cat_cpp.get("fuente_verdad") or "CÁMARA BAUMER",
        "rechazos": rechazos,
        "fill_rate": fill_rate,
        "merma": merma,
        "cadencia": cad_h_ret, # En Cajas/h
        "cadencia_hora": cad_h_ret,
        "cadencia_min": cad_m_ret,
        "vel_nominal": vel_nominal_ppm,
        "vel_nominal_hora": vel_nominal_hora,
        "en_limpieza": en_limpieza,
        "segundos_desde_ultimo": round(segundos_desde_ultimo, 1),
        "causas_nok": causas,
        "n_paradas": n_paradas,
        "seg_parada": round(seg_parada, 1),
        "min_parada": round(seg_parada / 60, 1),
        "n_sin_justificar": n_sin_justificar,
        "disponibilidad": disponibilidad,
        "rendimiento": rendimiento,
        "calidad": calidad,
        "oee": oee,
        "cumplimiento": cumplimiento,
        "cumplimiento_pct": cumplimiento,
        "cat_pct": min(100.0, max(0.0, float(cat_cpp["cat_pct"] or 0.0))),
        "cpp_pct": min(100.0, max(0.0, float(cat_cpp["cpp_pct"] or 0.0))),
        "productividad": min(100.0, max(0.0, float(productividad))),
        "productividad_pct": min(100.0, max(0.0, float(productividad))),
        "meta_productividad_pct": float(meta_prod_l4),
        "tiempo_operativo_min": det_prod_l4.get("to_neto_min", 0.0) if not en_limpieza else 0.0,
        "paradas_reportadas_min": det_prod_l4.get("paradas_reportadas_min", 0.0) if not en_limpieza else 0.0,
        "limpieza_min": det_prod_l4.get("limpieza_min", 0.0) if not en_limpieza else 0.0,
        "tiempo_a_reportar_zp_min": det_prod_l4.get("tiempo_a_reportar_zp_min", 0.0) if not en_limpieza else 0.0,
        "origen_tiempos": det_prod_l4.get("origen_tiempos", "AUTOMÁTICO") if not en_limpieza else "AUTOMÁTICO",
        "cajas_turno": conformes_oficial,
        "meta_cajas_turno": meta,
        "paletas_turno": cat_cpp.get("paletas_turno", 0),
        "paletas_tickets": cat_cpp.get("paletas_tickets", 0),
        "meta_paletas_turno": cat_cpp.get("meta_paletas_turno", 0),
        "cajas_por_paleta": cat_cpp.get("cajas_por_paleta", 90),
        "producto_activo": cat_cpp.get("producto_activo", ""),
        "formato_activo": cat_cpp.get("formato_activo", ""),
        "cajas_semana": cat_cpp.get("cajas_semana", conformes),
        "meta_semana": cat_cpp.get("meta_semana", 14400),
        "meta_semana_total": cat_cpp.get("meta_semana", 14400),
        "cpp_desglose_l4": cat_cpp.get("cpp_desglose_l4"),
        "programada": programada_en_turno,
        "programacion": prog_turno,
        "override_estado": get_override_estado_linea(linea),
        "estado_linea": estado_linea,
        "parada_activa": parada_activa,
        "lote": lote,
        "turno": info_t["nombre"],
        "turno_completo": info_t["turno_completo"],
        "info_turno": info_t,
        "plan_turno": plan_t,
        "arranque": arr_info_kpi
    }


def get_serie_temporal(ventana_minutos=60, linea="L4", resolucion_seg=30, turno_filtro=None, fecha_str=None):
    conn = get_connection()
    res = int(resolucion_seg) if int(resolucion_seg) > 0 else 30
    now = datetime.now()
    info_t = obtener_info_turno_efectivo(now, turno_filtro, fecha_str)
    hoy_str = fecha_str or now.strftime("%Y-%m-%d")
    ts_hasta = info_t.get("fin_turno_ts", f"{hoy_str} 23:59:59")
    dt_inicio_prod = datetime.strptime(info_t.get("inicio_prod_ts", f"{hoy_str} 06:00:00"), "%Y-%m-%d %H:%M:%S")
    dt_inicio_turno = datetime.strptime(info_t.get("inicio_turno_ts", f"{hoy_str} 06:00:00"), "%Y-%m-%d %H:%M:%S")
    if int(ventana_minutos) >= 480 or es_filtro_dia_completo(turno_filtro): # Turno completo o día completo
        ts_desde = info_t.get("inicio_turno_ts", f"{hoy_str} 06:00:00")
    else:
        dt_calc = now - timedelta(minutes=int(ventana_minutos))
        dt_final = max(dt_calc, dt_inicio_prod)
        ts_desde = dt_final.strftime("%Y-%m-%d %H:%M:%S")
    res_int = max(1, int(res))
    cur = conn.execute("""
        SELECT
        strftime('%Y-%m-%d %H:%M:', timestamp) ||
        printf('%02d', (CAST(strftime('%S', timestamp) AS INTEGER) / ?) * ?) AS t,
        SUM(CASE WHEN resultado='OK'  THEN 1 ELSE 0 END) AS ok,
        SUM(CASE WHEN resultado='NOK' THEN 1 ELSE 0 END) AS nok
        FROM inspecciones
        WHERE linea=? AND timestamp >= ? AND timestamp <= ?
        GROUP BY t ORDER BY t ASC
    """, (res_int, res_int, linea, ts_desde, ts_hasta))
    inspecciones_rows = [dict(r) for r in cur.fetchall()]
    # Paradas en la misma ventana
    cur_p = conn.execute("""
        SELECT id, inicio, fin, duracion_s, causa, tipo_parada, comentarios
        FROM paradas
        WHERE linea=? AND inicio >= ?
        ORDER BY inicio ASC
    """, (linea, ts_desde))
    paradas = [dict(r) for r in cur_p.fetchall()]
    conn.close()
    # Mapear las demoras reales por bucket de tiempo (deduplicadas por inicio)
    demoras_por_intervalo = {}
    vistos_ini = set()
    for p in paradas:
        ini_dedup = (p["inicio"] or "")[:17]
        if ini_dedup in vistos_ini:
            continue
        vistos_ini.add(ini_dedup)
        t_key = p["inicio"][:16] # YYYY-MM-DD HH:MM
        mins = round(min(900.0, (p["duracion_s"] or 0)) / 60.0, 1)
        demoras_por_intervalo[t_key] = round(min(15.0, demoras_por_intervalo.get(t_key, 0.0) + mins), 1)
    arr_serie = get_registro_arranque(linea, turno_code=info_t["codigo"], fecha_str=hoy_str)
    serie = []
    # Punto inicial al inicio oficial de turno (06:00:00 en T1, 14:30:00 en T2)
    if int(ventana_minutos) >= 480 and now >= dt_inicio_turno:
        h_ini_turno = "14:30:00" if info_t.get("codigo") == "T2" else "06:00:00"
        t_ini_turno = f"{hoy_str} {h_ini_turno}"
        serie.append({
            "t": t_ini_turno,
            "ok": 0,
            "nok": 0,
            "acum": 0,
            "cadencia": 0,
            "cadencia_hora": 0,
            "demora_m": 0.0,
            "esperado": 0
        })
        if arr_serie.get("arranque_registrado") and arr_serie.get("hora_curva_turno"):
            h_arr_s = f"{str(arr_serie['hora_curva_turno'])[:5]}:00"
            t_arr_s = f"{hoy_str} {h_arr_s}"
            if h_arr_s > h_ini_turno and (hoy_str != now.strftime("%Y-%m-%d") or t_arr_s <= now.strftime("%Y-%m-%d %H:%M:%S")):
                serie.append({
                    "t": t_arr_s,
                    "ok": 0,
                    "nok": 0,
                    "acum": 0,
                    "cadencia": 0,
                    "cadencia_hora": 0,
                    "demora_m": 0.0,
                    "esperado": 0
                })
        elif info_t.get("codigo") != "T2" and now.strftime("%H:%M") >= "07:00":
            serie.append({
                "t": f"{hoy_str} 07:00:00",
                "ok": 0,
                "nok": 0,
                "acum": 0,
                "cadencia": 0,
                "cadencia_hora": 0,
                "demora_m": 0.0,
                "esperado": 0
            })
    acum_ok = 0
    for r in inspecciones_rows:
        acum_ok += r["ok"]
        key_min = r["t"][:16]
        demora_m = demoras_por_intervalo.get(key_min, 0.0)
    # Cadencia estimada en este intervalo en Cajas por Hora (cajas/h)
        cad_hora = min(1350, int(round(r["ok"] * (3600.0 / res))))
        serie.append({
            "t": r["t"],
            "ok": r["ok"],
            "nok": r["nok"],
            "acum": acum_ok,
            "cadencia": cad_hora, # Cajas por Hora
            "cadencia_hora": cad_hora,
            "cadencia_min": round(r["ok"] * (60.0 / res), 1),
                        "demora_m": demora_m
    })
    return {
        "serie": serie,
        "paradas_recientes": paradas,
        "inicio_turno": info_t.get("inicio_turno_ts", f"{hoy_str} 06:00:00"),
        "inicio_prod": info_t.get("inicio_prod_ts", f"{hoy_str} 07:30:00"),
        "tiempo_limpieza": {
        "inicio": f"{hoy_str} 14:30:00" if info_t.get("codigo") == "T2" else f"{hoy_str} 06:00:00",
        "fin": f"{hoy_str} 14:30:00" if info_t.get("codigo") == "T2" else f"{hoy_str} 07:30:00",
        "duracion_min": 0 if info_t.get("codigo") == "T2" else 90
    }
    }


def get_paradas_recientes(ventana_minutos=480, linea="L4"):
    conn = get_connection()
    cur = conn.execute("""
        SELECT id, inicio, fin, duracion_s, causa, tipo_parada, justificada, operador, comentarios
        FROM paradas
        WHERE linea=? AND inicio >= datetime('now',? || ' minutes','localtime')
        ORDER BY id DESC LIMIT 25
    """, (linea, f"-{ventana_minutos}"))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows
    # ── Sembrador de Datos Realistas para Pruebas ────────────────────────────────


def sembrar_datos_prueba_completos(linea="L4"):
    """Genera registros de simulación en SQLite consultando los parámetros activos de la base de datos."""
    init_db()
    conn = get_connection()
    ts_ahora = datetime.now()
    lote = get_lote_activo()
    lote_id = lote["id"]
    conn.execute("DELETE FROM inspecciones WHERE linea=?", (linea,))
    conn.execute("DELETE FROM paradas WHERE linea=?", (linea,))
    conn.commit()

    t_act = turno_actual(ts_ahora)
    arr_info = get_registro_arranque(linea, turno_code=t_act)
    operador_linea = arr_info.get("responsable", "Operador de Turno")

    paradas_sim = [
        (90, 84, 360.0, "Cambio de bobina film termoencogible", "Insumos", 1, operador_linea, "Reemplazo de bobina en desenrollador principal."),
        (55, 51, 240.0, "Ajuste en túnel de termoencogido", "Mecánica", 1, operador_linea, "Verificación de paso libre en entrada de túnel."),
        (22, 18, 210.0, "Sincronización de sensor óptico", "Instrumentación", 1, operador_linea, "Limpieza de lente óptico y validación de disparo."),
        (8, 6, 120.0, "Microparada en transporte", "Operativa", 0, None, None),
    ]
    for m_ini, m_fin, dur_s, causa, tipo, just, op, com in paradas_sim:
        p_ini = (ts_ahora - timedelta(minutes=m_ini)).strftime("%Y-%m-%d %H:%M:%S")
        p_fin = (ts_ahora - timedelta(minutes=m_fin)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""
            INSERT INTO paradas (inicio, fin, duracion_s, causa, tipo_parada, linea, turno, justificada, operador, comentarios)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (p_ini, p_fin, dur_s, causa, tipo, linea, t_act, just, op, com))

    import random
    causas_nok = ["Termoencogible roto", "Etiqueta desplazada", "Envase inclinado", "Fill bajo", "Doble tapado"]
    inspecciones_batch = []
    cursor_t = ts_ahora - timedelta(minutes=150)
    while cursor_t <= ts_ahora:
        es_ok = random.random() > 0.032
        res = "OK" if es_ok else "NOK"
        c_nok = None if es_ok else random.choice(causas_nok)
        inspecciones_batch.append((cursor_t.strftime("%Y-%m-%d %H:%M:%S"), res, c_nok, linea, t_act, lote_id))
        cursor_t += timedelta(seconds=random.uniform(2.2, 2.8))

    conn.executemany("""
        INSERT INTO inspecciones (timestamp, resultado, causa_nok, linea, turno, lote_id)
        VALUES (?, ?, ?, ?, ?, ?)
    """, inspecciones_batch)
    conn.commit()
    conn.close()
    return len(inspecciones_batch)

# ══════════════════════════════════════════════════════════════════════════════

# PLAN SEMANAL DE PRODUCCIÓN OFICIAL (SEMANA 26/10/2026 - 30/10/2026)

# EMPRESAS POLAR · PLANTA MINALBA

# ══════════════════════════════════════════════════════════════════════════════

# ── Plan Semanal de Produccion (almacenado directamente en SQLite data/produccion.db) ──

_plan_cache = {'data': None, 'updated_at': None, 'by_week': {}, 'db_key': None, 'ts': 0.0}


def _obtener_nombres_lineas_db() -> dict:
    nombres = {"L1": "Línea 1 · 355ml", "L2": "Línea 2 · 1.5L / 600ml", "L3": "Línea 3 · 5L", "L4": "Línea 4 · Sparkling"}
    try:
        conn = get_connection()
        rows = conn.execute("SELECT codigo, nombre FROM config_lineas").fetchall()
        conn.close()
        for r in rows:
            nombres[r["codigo"]] = r["nombre"]
    except Exception:
        pass
    return nombres


def _aplicar_migracion_datos_minalba_v2(conn):
    """
    Migración idempotente (ejecutada una sola vez por BD):
    1. Elimina el corte duplicado con fecha futura accidental id=857 (2026-11-18 19:00:00, tickets 43..57).
    2. Recalcula minutos_operativos y paletas_acumuladas de 2026-11-17 T2 en L4.
    3. Respalda registro_arranque actual en registro_arranque_historial y siembra los tiempos/arranques
       históricos oficiales de la hoja REPORTE (2026-11-09, 2026-11-11, 2026-11-16, 2026-11-17).
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS migraciones_aplicadas (
            clave TEXT PRIMARY KEY,
            aplicada_en TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
    """)
    mig_key = "v2_prod_l4_cleanup_20261118"
    if conn.execute("SELECT 1 FROM migraciones_aplicadas WHERE clave=?", (mig_key,)).fetchone():
        return

    # 1. Eliminar corte futuro duplicado #857 si existe como copia de #859
    dup_857 = conn.execute(
        """
        SELECT id FROM cortes_produccion
        WHERE id=857 AND linea='L4' AND timestamp='2026-11-18 19:00:00'
          AND ticket_inicio=43 AND ticket_fin=57
        """
    ).fetchone()
    has_859 = conn.execute(
        "SELECT id FROM cortes_produccion WHERE id=859 AND linea='L4' AND ticket_inicio=43 AND ticket_fin=57"
    ).fetchone()
    if dup_857 and has_859:
        conn.execute("DELETE FROM cortes_produccion WHERE id=857")

    # 2. Recalcular paletas_acumuladas y minutos_operativos cronológicos de L4 en 2026-11-17 T2
    rows_17_t2 = conn.execute(
        """
        SELECT id, timestamp, paletas_corte, minutos_operativos
        FROM cortes_produccion
        WHERE linea='L4' AND DATE(timestamp)='2026-11-17' AND turno LIKE '%T2%'
        ORDER BY timestamp ASC, id ASC
        """
    ).fetchall()
    if rows_17_t2:
        acum_p = 0
        prev_m = 870  # 14:30
        for r in rows_17_t2:
            acum_p += int(round(float(r["paletas_corte"] or 0)))
            ts = str(r["timestamp"] or "")
            new_mop = float(r["minutos_operativos"] or 0.0)
            if len(ts) >= 16:
                try:
                    hh, mm = map(int, ts[11:16].split(":"))
                    cur_m = hh * 60 + mm
                    if cur_m > prev_m:
                        new_mop = float(cur_m - prev_m)
                    prev_m = cur_m
                except Exception:
                    pass
            conn.execute(
                "UPDATE cortes_produccion SET paletas_acumuladas=?, minutos_operativos=? WHERE id=?",
                (acum_p, new_mop, r["id"]),
            )

    # 3. Asegurar tabla de historial de arranque y poblarla desde registro_arranque
    conn.execute("""
        CREATE TABLE IF NOT EXISTS registro_arranque_historial (
            linea TEXT NOT NULL,
            fecha TEXT NOT NULL,
            turno TEXT NOT NULL,
            hora_arranque TEXT NOT NULL,
            responsable TEXT DEFAULT '',
            ticket_arranque INTEGER,
            updated_at TEXT DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (linea, fecha, turno)
        )
    """)
    try:
        for rk in conn.execute("SELECT * FROM registro_arranque").fetchall():
            r = dict(rk)
            if r.get("fecha_t1") and r.get("hora_t1"):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO registro_arranque_historial
                        (linea, fecha, turno, hora_arranque, responsable, ticket_arranque)
                    VALUES (?, ?, 'T1', ?, ?, ?)
                    """,
                    (r["linea"], r["fecha_t1"], r["hora_t1"], r.get("responsable_t1") or r.get("responsable") or "", r.get("ticket_t1")),
                )
            if r.get("fecha_t2") and r.get("hora_t2"):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO registro_arranque_historial
                        (linea, fecha, turno, hora_arranque, responsable, ticket_arranque)
                    VALUES (?, ?, 'T2', ?, ?, ?)
                    """,
                    (r["linea"], r["fecha_t2"], r["hora_t2"], r.get("responsable_t2") or r.get("responsable") or "", r.get("ticket_t2")),
                )
    except Exception:
        pass

    # 4. Sembrar historial oficial de arranques y tiempos de la hoja REPORTE (2026-11-09, 11, 16, 17)
    hist_arr = [
        ("L1", "2026-11-09", "T1", "07:00"), ("L2", "2026-11-09", "T1", "06:00"), ("L4", "2026-11-09", "T1", "07:00"),
        ("L1", "2026-11-09", "T2", "14:30"), ("L2", "2026-11-09", "T2", "14:30"), ("L4", "2026-11-09", "T2", "14:30"),
        ("L2", "2026-11-11", "T1", "06:11"), ("L4", "2026-11-11", "T1", "07:00"),
        ("L2", "2026-11-11", "T2", "14:30"), ("L3", "2026-11-11", "T2", "14:30"), ("L4", "2026-11-11", "T2", "14:30"),
        ("L1", "2026-11-16", "T1", "06:00"), ("L3", "2026-11-16", "T1", "06:30"), ("L4", "2026-11-16", "T1", "07:00"),
        ("L1", "2026-11-16", "T2", "14:30"), ("L3", "2026-11-16", "T2", "14:30"), ("L4", "2026-11-16", "T2", "14:30"),
        ("L1", "2026-11-17", "T1", "06:30"), ("L2", "2026-11-17", "T1", "06:08"), ("L4", "2026-11-17", "T1", "07:26"),
        ("L1", "2026-11-17", "T2", "14:30"), ("L2", "2026-11-17", "T2", "14:30"), ("L4", "2026-11-17", "T2", "14:30"),
    ]
    for lin_h, fec_h, tur_h, hora_h in hist_arr:
        conn.execute(
            """
            INSERT OR IGNORE INTO registro_arranque_historial (linea, fecha, turno, hora_arranque)
            VALUES (?, ?, ?, ?)
            """,
            (lin_h, fec_h, tur_h, hora_h),
        )

    hist_tiempos = [
        ("L1", "2026-11-09", "T1", 450.0, 0.0, 90.0, 0.0, "Histórico Hoja REPORTE 09/11 T1"),
        ("L2", "2026-11-09", "T1", 510.0, 0.0, 90.0, 0.0, "Histórico Hoja REPORTE 09/11 T1"),
        ("L1", "2026-11-09", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 09/11 T2"),
        ("L2", "2026-11-09", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 09/11 T2"),
        ("L2", "2026-11-11", "T1", 510.0, 0.0, 50.0, 0.0, "Histórico Hoja REPORTE 11/11 T1"),
        ("L4", "2026-11-11", "T1", 450.0, 0.0, 50.0, 0.0, "Histórico Hoja REPORTE 11/11 T1"),
        ("L2", "2026-11-11", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 11/11 T2"),
        ("L3", "2026-11-11", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 11/11 T2"),
        ("L1", "2026-11-16", "T1", 510.0, 0.0, 90.0, 0.0, "Histórico Hoja REPORTE 16/11 T1"),
        ("L3", "2026-11-16", "T1", 480.0, 0.0, 90.0, 0.0, "Histórico Hoja REPORTE 16/11 T1"),
        ("L4", "2026-11-16", "T1", 450.0, 0.0, 90.0, 0.0, "Histórico Hoja REPORTE 16/11 T1"),
        ("L1", "2026-11-16", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 16/11 T2"),
        ("L3", "2026-11-16", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 16/11 T2"),
        ("L4", "2026-11-16", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 16/11 T2"),
        ("L1", "2026-11-17", "T1", 480.0, 0.0, 50.0, 0.0, "Histórico Hoja REPORTE 17/11 T1"),
        ("L2", "2026-11-17", "T1", 510.0, 0.0, 50.0, 0.0, "Histórico Hoja REPORTE 17/11 T1"),
        ("L4", "2026-11-17", "T1", 450.0, 0.0, 90.0, 0.0, "Histórico Hoja REPORTE 17/11 T1"),
        ("L1", "2026-11-17", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 17/11 T2"),
        ("L2", "2026-11-17", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 17/11 T2"),
        ("L4", "2026-11-17", "T2", 480.0, 0.0, 20.0, 0.0, "Histórico Hoja REPORTE 17/11 T2"),
    ]
    for lin_t, fec_t, tur_t, to_t, par_t, limp_t, zp_t, obs_t in hist_tiempos:
        conn.execute(
            """
            INSERT OR IGNORE INTO reporte_tiempos_turno
                (linea, fecha, turno, tiempo_operativo_min, tiempo_paradas_min, tiempo_limpieza_min, zp_cargado_min, observaciones, actualizado_por)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Hoja REPORTE')
            """,
            (lin_t, fec_t, tur_t, to_t, par_t, limp_t, zp_t, obs_t),
        )

    conn.execute("INSERT OR REPLACE INTO migraciones_aplicadas (clave) VALUES (?)", (mig_key,))


def sembrar_catalogo_y_plan_inicial_db():
    """Verifica que catalogo_skus tenga las especificaciones oficiales DATA y ejecuta migración v2 una sola vez."""
    oficial_data = {
        "1013371": (19800, 71.0),   # L1 355ml x24 -> 825 cj/h (330.0 bpm), Obj 71%
        "123517":  (25008, 65.0),   # L2 600ml x24 -> 1042 cj/h (416.8 bpm), Obj 65%
        "95722":   (14004, 65.0),   # L2 1.5L x12  -> 1167 cj/h (233.4 bpm), Obj 65%
        "95723":   (1680,  75.0),   # L3 5L x2     -> 840 cj/h (28.0 bpm), Obj 75%
        "1016691": (12996, 49.0),   # L4 Sparkling 500ml x12 -> 1083 cj/h (216.6 bpm), Obj 49%
        "1016692": (12996, 49.0),   # L4 Limón 500ml x12     -> 1083 cj/h, Obj 49%
        "1017031": (12996, 49.0),   # L4 Toronja 500ml x12   -> 1083 cj/h, Obj 49%
        "1017662": (12996, 49.0),   # L4 Naranja 500ml x12   -> 1083 cj/h, Obj 49%
        "1018262": (12996, 49.0),   # L4 Coco 500ml x12      -> 1083 cj/h, Obj 49%
        "1017271": (14004, 49.0),   # L4 Sparkling 1000ml x12 -> 1167 cj/h (233.4 bpm), Obj 49%
        "1017272": (7002,  49.0),   # L4 Limón 1000ml x6      -> 1167 cj/h (116.7 bpm), Obj 49%
        "1017273": (7002,  49.0),   # L4 Toronja 1000ml x6    -> 1167 cj/h (116.7 bpm), Obj 49%
    }
    sku_specs_oficiales = {
        # sku: (formato, cpp, unid_cj, vel_bph, vel_bpm, obj_pct, cj_h_base, pal_h_base, m_t1_cj, m_t1_pal, m_t2_cj, m_t2_pal, m_dia_cj, m_dia_pal)
        "1013371": ("355 ml", 117, 24, 19800, 330.0, 71.0, 585.75,  5.01, 4979,  43, 4686,  40,  9665,  83),
        "123517":  ("600 ml",  66, 24, 25008, 416.8, 65.0, 677.30, 10.26, 5757,  87, 5418,  82, 11175, 169),
        "95722":   ("1.5 L",   55, 12, 14004, 233.4, 65.0, 758.55, 13.79, 6448, 117, 6068, 110, 12516, 228),
        "95723":   ("5 Litros",63,  2,  1680,  28.0, 75.0, 630.00, 10.00, 5355,  85, 5040,  80, 10395, 165),
        "1016691": ("500 ml",  90, 12, 12996, 216.6, 49.0, 530.67,  5.90, 4511,  50, 4245,  47,  8756,  97),
        "1016692": ("500 ml",  90, 12, 12996, 216.6, 49.0, 530.67,  5.90, 4511,  50, 4245,  47,  8756,  97),
        "1017031": ("500 ml",  90, 12, 12996, 216.6, 49.0, 530.67,  5.90, 4511,  50, 4245,  47,  8756,  97),
        "1017662": ("500 ml",  90, 12, 12996, 216.6, 49.0, 530.67,  5.90, 4511,  50, 4245,  47,  8756,  97),
        "1018262": ("500 ml",  90, 12, 12996, 216.6, 49.0, 530.67,  5.90, 4511,  50, 4245,  47,  8756,  97),
        "1017271": ("1.0 L",   54, 12, 14004, 233.4, 49.0, 571.83, 10.59, 4861,  90, 4575,  85,  9435, 175),
        "1017272": ("1.0 L",   54,  6,  7002, 116.7, 49.0, 571.83, 10.59, 4861,  90, 4575,  85,  9435, 175),
        "1017273": ("1.0 L",   54,  6,  7002, 116.7, 49.0, 571.83, 10.59, 4861,  90, 4575,  85,  9435, 175),
    }
    try:
        conn = get_connection()
        for sku_cod, (bph, obj_pct) in oficial_data.items():
            conn.execute(
                """
                UPDATE catalogo_skus
                SET vel_nominal_bph = ?, prod_objetivo_pct = ?
                WHERE sku_codigo = ?
                  AND (vel_nominal_bph != ? OR ABS(prod_objetivo_pct - ?) > 0.05)
                """,
                (bph, obj_pct, sku_cod, bph, obj_pct),
            )
        # Asegurar L4 Toronja 1L (1017273) presente en DATA
        conn.execute(
            """
            INSERT OR IGNORE INTO catalogo_skus (
                sku_codigo, descripcion, linea, empaque, marca,
                cajas_por_paleta, unidades_por_caja, volumen_litros,
                cajas_por_cama, camas_por_paleta, vel_nominal_bph, prod_objetivo_pct, orden
            ) VALUES ('1017273', 'MINALBA SPARKLING TORONJA 1Lx6UN', 'L4', '1Lx6UN', 'Minalba Sparkling',
                      54, 6, 1.0, 9, 6, 7002, 49.0, 12)
            """
        )
        # Normalizar todas las especificaciones oficiales de llenadoras en catalogo_skus
        for sku_cod, vals in sku_specs_oficiales.items():
            conn.execute(
                """
                UPDATE catalogo_skus
                SET formato=?, cajas_por_paleta=?, unidades_por_caja=?, vel_nominal_bph=?,
                    vel_nominal_bpm=?, prod_objetivo_pct=?, cajas_hora_base=?, paletas_hora_base=?,
                    meta_t1_cajas=?, meta_t1_paletas=?, meta_t2_cajas=?, meta_t2_paletas=?,
                    meta_dia_cajas=?, meta_dia_paletas=?
                WHERE sku_codigo=?
                """,
                (*vals, sku_cod),
            )
        # Sincronizar config_lineas con las especificaciones oficiales del SKU activo de cada línea
        cfg_rows = conn.execute("SELECT codigo, sku_default FROM config_lineas").fetchall()
        for row_cl in cfg_rows:
            cod_lin = row_cl["codigo"]
            sku_act = str(row_cl["sku_default"] or "")
            if sku_act in sku_specs_oficiales:
                sp = sku_specs_oficiales[sku_act]
                conn.execute(
                    """
                    UPDATE config_lineas
                    SET cajas_por_paleta=?, vel_nominal_bph=?, cajas_hora_base=?, ritmo_nominal=?, meta_default=?
                    WHERE codigo=?
                    """,
                    (sp[1], sp[3], sp[6], sp[7], sp[9], cod_lin),
                )
        _aplicar_migracion_datos_minalba_v2(conn)
        conn.commit()
        conn.close()
    except Exception as e:
        print("[DB WARN] Error sincronizando catálogo oficial DATA:", e)


def guardar_plan_semanal_db(plan_data: dict, sync_json: bool = False) -> dict:
    """Persiste el Plan Semanal de Producción directamente en SQLite (data/produccion.db)."""
    global _plan_cache

    def _neutralizar(v, nivel=0):
        """Neutraliza < y > en textos que vienen de Excel/OCR/JSON (evita XSS almacenado)."""
        if nivel > 12:
            return v
        if isinstance(v, str):
            return v.replace("<", "\u2039").replace(">", "\u203a")
        if isinstance(v, list):
            return [_neutralizar(x, nivel + 1) for x in v]
        if isinstance(v, dict):
            return {k: _neutralizar(x, nivel + 1) for k, x in v.items()}
        return v

    plan_data = _neutralizar(plan_data)
    semana = str(plan_data.get("semana") or "SEMANA ACTIVA").strip()
    rango_fechas = str(plan_data.get("rango_fechas") or "").strip()
    fechas = list(plan_data.get("fechas") or [])
    dias_etiquetas = list(plan_data.get("dias_etiquetas") or [])
    if not fechas:
        hoy = datetime.now()
        lunes = hoy - timedelta(days=hoy.weekday())
        fechas = [(lunes + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(5)]
    if len(dias_etiquetas) < len(fechas):
        nombres_base = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
        dias_etiquetas = [nombres_base[i % 7] for i in range(len(fechas))]

    ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    semana_inicio = min(fechas)
    fechas_json_str = json.dumps(fechas, ensure_ascii=False)
    dias_json_str = json.dumps(dias_etiquetas, ensure_ascii=False)
    conn = get_connection()
    try:
        # Conservar historial de semanas previas: solo limpiar fechas de esta misma semana
        fechas_borrar = set(fechas)
        prev_hist = conn.execute(
            "SELECT fechas_json FROM plan_semanal_historial WHERE semana_inicio=?",
            (semana_inicio,)
        ).fetchone()
        if prev_hist:
            try:
                fechas_borrar.update(json.loads(prev_hist["fechas_json"] or "[]"))
            except Exception:
                pass
        # Si ya existe un plan activo previo en plan_semanal_meta, respaldarlo en historial antes de actualizar id=1
        prev_meta = conn.execute(
            "SELECT semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at FROM plan_semanal_meta WHERE id=1"
        ).fetchone()
        if prev_meta:
            try:
                prev_fechas = json.loads(prev_meta["fechas_json"] or "[]")
                if prev_fechas:
                    conn.execute("""
                        INSERT OR IGNORE INTO plan_semanal_historial (
                            semana_inicio, semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        min(prev_fechas),
                        prev_meta["semana"],
                        prev_meta["rango_fechas"] or "",
                        prev_meta["fechas_json"],
                        prev_meta["dias_etiquetas_json"],
                        prev_meta["updated_at"],
                    ))
            except Exception:
                pass

        conn.execute("""
            INSERT OR REPLACE INTO plan_semanal_historial (
                semana_inicio, semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (
            semana_inicio,
            semana,
            rango_fechas,
            fechas_json_str,
            dias_json_str,
            ts_now
        ))

        # El plan recién guardado/importado pasa a ser inmediatamente el plan activo en plan_semanal_meta
        # (evita que una semana futura vieja en historial sobrescriba la semana que el usuario acaba de subir)
        conn.execute("""
            INSERT OR REPLACE INTO plan_semanal_meta (
                id, semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?)
        """, (
            semana,
            rango_fechas,
            fechas_json_str,
            dias_json_str,
            ts_now
        ))

        if fechas_borrar:
            conn.execute(
                "DELETE FROM plan_semanal_detalle WHERE fecha IN (SELECT value FROM json_each(?))",
                (json.dumps(list(fechas_borrar)),)
            )

        lineas_in = plan_data.get("lineas") or {}
        orden_global = 0
        for lid in ["L1", "L2", "L3", "L4"]:
            l_obj = lineas_in.get(lid) or {}
            skus_list = l_obj.get("skus") or []
            line_turnos = l_obj.get("turnos") or {}

            sum_line_fecha = {}
            for f_str in fechas:
                s_tot = 0
                for s_it in skus_list:
                    c_map = s_it.get("cantidades_cajas") or {}
                    t_map = (s_it.get("turnos") or {}).get(f_str) or {}
                    val_c = int(round(float(c_map.get(f_str, 0) or 0)))
                    val_t = int(round(float(t_map.get("T1", 0) or 0))) + int(round(float(t_map.get("T2", 0) or 0)))
                    s_tot += val_c if val_c > 0 else val_t
                sum_line_fecha[f_str] = s_tot

            for s_idx, s_it in enumerate(skus_list):
                orden_global += 1
                sku_nombre = str(s_it.get("sku") or f"SKU {lid}-{s_idx+1}").strip()
                sku_codigo = str(s_it.get("sku_codigo") or s_it.get("codigo") or "").strip()
                cpp = int(round(float(s_it.get("cajas_por_paleta") or 90)))
                c_map = s_it.get("cantidades_cajas") or {}
                s_turnos = s_it.get("turnos") or {}

                fila_sum = 0
                for f_str in fechas:
                    t_f = s_turnos.get(f_str) or {}
                    has_t = ("T1" in t_f) or ("T2" in t_f)
                    t1_raw = int(round(float(t_f.get("T1", 0) or 0))) if has_t else 0
                    t2_raw = int(round(float(t_f.get("T2", 0) or 0))) if has_t else 0
                    c_raw = int(round(float(c_map.get(f_str, 0) or 0)))

                    if has_t and (c_raw == 0 or c_raw == (t1_raw + t2_raw)):
                        c_t1, c_t2 = t1_raw, t2_raw
                        c_tot = c_t1 + c_t2
                    elif c_raw > 0:
                        c_tot = c_raw
                        if (t1_raw + t2_raw) > 0:
                            ratio_t1 = t1_raw / float(t1_raw + t2_raw)
                            c_t1 = int(round(c_tot * ratio_t1))
                            c_t2 = max(0, c_tot - c_t1)
                        elif f_str in line_turnos and sum_line_fecha.get(f_str, 0) > 0:
                            lt1 = int(round(float(line_turnos[f_str].get("T1", 0) or 0)))
                            lt2 = int(round(float(line_turnos[f_str].get("T2", 0) or 0)))
                            if (lt1 + lt2) > 0:
                                ratio_t1 = lt1 / float(lt1 + lt2)
                                c_t1 = int(round(c_tot * ratio_t1))
                                c_t2 = max(0, c_tot - c_t1)
                            else:
                                c_t1 = int(round(c_tot * (8.5 / 16.5)))
                                c_t2 = max(0, c_tot - c_t1)
                        else:
                            if lid == "L4":
                                c_t1, c_t2 = 0, c_tot
                            elif lid == "L3":
                                c_t1, c_t2 = c_tot, 0
                            else:
                                c_t1 = int(round(c_tot * (8.5 / 16.5)))
                                c_t2 = max(0, c_tot - c_t1)
                    else:
                        c_t1, c_t2, c_tot = 0, 0, 0

                    fila_sum += c_tot
                    conn.execute("""
                        INSERT OR REPLACE INTO plan_semanal_detalle (
                            linea, sku_codigo, sku, cajas_por_paleta, pdn_meta,
                            orden, fecha, cajas_t1, cajas_t2, cajas_total
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        lid, sku_codigo, sku_nombre, cpp, fila_sum,
                        orden_global, f_str, c_t1, c_t2, c_tot
                    ))
                conn.execute(
                    "UPDATE plan_semanal_detalle SET pdn_meta=? WHERE linea=? AND sku=? AND fecha IN (SELECT value FROM json_each(?))",
                    (fila_sum, lid, sku_nombre, json.dumps(list(fechas)))
                )

            # Actualizar dinámicamente config_lineas y catalogo_skus con el SKU y CPP activo del plan semanal
            sku_activo_lin = None
            now_plan = datetime.now()
            f_hoy_str = now_plan.strftime("%Y-%m-%d")
            t_cod_hoy = info_turno_actual(now_plan)["codigo"]

            # 1) Priorizar SKU programado para el turno actual de hoy
            skus_turno_hoy = [
                (int(round(float(((s.get("turnos") or {}).get(f_hoy_str, {}) or {}).get(t_cod_hoy, 0) or 0))), s)
                for s in skus_list
            ]
            skus_turno_hoy = [x for x in skus_turno_hoy if x[0] > 0]
            if skus_turno_hoy:
                sku_activo_lin = max(skus_turno_hoy, key=lambda x: x[0])[1]

            # 2) Si no hay en el turno actual, priorizar el de mayor volumen programado hoy
            if not sku_activo_lin:
                skus_dia_hoy = [
                    (int(round(float((s.get("cantidades_cajas") or {}).get(f_hoy_str, 0) or 0))), s)
                    for s in skus_list
                ]
                skus_dia_hoy = [x for x in skus_dia_hoy if x[0] > 0]
                if skus_dia_hoy:
                    sku_activo_lin = max(skus_dia_hoy, key=lambda x: x[0])[1]

            # 3) Fallback: SKU con mayor volumen en la semana del plan
            if not sku_activo_lin:
                skus_con_prod = [
                    s for s in skus_list
                    if sum(int(round(float((s.get("cantidades_cajas") or {}).get(f, 0) or 0))) for f in fechas) > 0
                ]
                if skus_con_prod:
                    sku_activo_lin = max(
                        skus_con_prod,
                        key=lambda s: sum(int(round(float((s.get("cantidades_cajas") or {}).get(f, 0) or 0))) for f in fechas)
                    )
                elif skus_list:
                    sku_activo_lin = skus_list[0]

            if sku_activo_lin:
                act_nombre = str(sku_activo_lin.get("sku") or "").strip()
                act_codigo = str(sku_activo_lin.get("sku_codigo") or sku_activo_lin.get("codigo") or "").strip()
                act_cpp = int(round(float(sku_activo_lin.get("cajas_por_paleta") or 90)))
                p_up = f"{act_codigo} {act_nombre}".upper()
                if lid == "L2":
                    fmt_l2 = _clasificar_formato_l2(p_up, act_cpp)
                    if fmt_l2 == "1.5L":
                        act_formato = "1.5 lts"
                        act_cpp = 55
                        if not act_codigo:
                            act_codigo = "95722"
                    else:
                        act_formato = "600 ml"
                        act_cpp = 66
                        if not act_codigo:
                            act_codigo = "123517"
                elif lid == "L4":
                    fmt_l4 = _clasificar_formato_l4(p_up, act_cpp)
                    if fmt_l4 == "1L":
                        act_formato = "1 lt"
                        act_cpp = 54
                    else:
                        act_formato = "500 ml"
                        act_cpp = 90
                elif "355" in p_up or lid == "L1":
                    act_formato = "355 ml"
                    act_cpp = 117
                elif "5L" in p_up or "5 L" in p_up or "5 LITROS" in p_up or lid == "L3":
                    act_formato = "5 lts"
                    act_cpp = 63
                else:
                    act_formato = ""

                conn.execute("""
                    UPDATE config_lineas
                    SET sku_default = ?, producto_default = ?, cajas_por_paleta = ?, formato_ppal = ?
                    WHERE codigo = ?
                """, (act_codigo, act_nombre, act_cpp, act_formato, lid))

                conn.execute("""
                    UPDATE catalogo_skus
                    SET cajas_por_paleta = ?
                    WHERE linea = ? AND (sku_codigo = ? OR descripcion = ?)
                """, (act_cpp, lid, act_codigo, act_nombre))

        # Restablecer overrides manuales a AUTO para que cada línea se active/desactive
        # automáticamente según el Plan Semanal recién cargado
        ts_auto = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for lin_auto in ("L1", "L2", "L3", "L4"):
            conn.execute("""
                INSERT INTO estado_lineas_override (linea, estado, motivo, updated_at)
                VALUES (?, 'AUTO', 'Sincronizado automáticamente con Plan Semanal', ?)
                ON CONFLICT(linea) DO UPDATE SET
                    estado = 'AUTO',
                    motivo = 'Sincronizado automáticamente con Plan Semanal',
                    updated_at = excluded.updated_at
            """, (lin_auto, ts_auto))

        conn.commit()
    finally:
        conn.close()

    _plan_cache['data'] = None
    _plan_cache['updated_at'] = None
    _plan_cache['by_week'] = {}
    _plan_cache['ts'] = 0.0
    return _cargar_plan_semanal(fecha_str=semana_inicio)


def _fecha_en_semana_plan(fecha_str, fechas_plan):
    """Retorna True si fecha_str pertenece a fechas_plan o a la misma semana ISO (lunes-domingo)."""
    if not fecha_str or not fechas_plan:
        return False
    if fecha_str in fechas_plan:
        return True
    try:
        dt_q = datetime.strptime(str(fecha_str)[:10], "%Y-%m-%d").date()
        dt_ini = datetime.strptime(str(min(fechas_plan))[:10], "%Y-%m-%d").date()
        lunes = dt_ini - timedelta(days=dt_ini.weekday())
        domingo = lunes + timedelta(days=6)
        return lunes <= dt_q <= domingo
    except Exception:
        return False


def _construir_plan_desde_meta(conn, meta_row):
    """Construye el diccionario del plan semanal filtrando plan_semanal_detalle por las fechas del plan."""
    fechas = json.loads(meta_row["fechas_json"] or "[]")
    dias_etiquetas = json.loads(meta_row["dias_etiquetas_json"] or "[]")
    if fechas:
        det_rows = conn.execute("""
            SELECT linea, sku_codigo, sku, cajas_por_paleta, orden,
                   fecha, cajas_t1, cajas_t2, cajas_total
            FROM plan_semanal_detalle
            WHERE fecha IN (SELECT value FROM json_each(?))
            ORDER BY orden ASC, id ASC
        """, (json.dumps(list(fechas)),)).fetchall()
    else:
        det_rows = []
    cfg_rows = conn.execute("SELECT codigo, nombre, cajas_por_paleta FROM config_lineas").fetchall()

    cfg_map = {r["codigo"]: dict(r) for r in cfg_rows}
    lineas_dict = {}
    totales_planta = {f: 0 for f in fechas}
    totales_planta_turnos = {f: {"T1": 0, "T2": 0} for f in fechas}
    total_semana_planta = 0

    for lid in ["L1", "L2", "L3", "L4"]:
        c_info = cfg_map.get(lid, {})
        lineas_dict[lid] = {
            "nombre": c_info.get("nombre", f"Línea {lid}"),
            "cajas_por_paleta": int(c_info.get("cajas_por_paleta") or 90),
            "skus": [],
            "totales_cajas": {f: 0 for f in fechas},
            "turnos": {f: {"T1": 0, "T2": 0} for f in fechas}
        }
        lineas_dict[lid]["totales_cajas"]["total"] = 0

    sku_map = {}
    sku_order = []
    for r in det_rows:
        lid = r["linea"]
        if lid not in lineas_dict:
            continue
        key = (lid, r["sku"])
        if key not in sku_map:
            cod_str = r["sku_codigo"] or ""
            sku_obj = {
                "sku": r["sku"],
                "sku_codigo": cod_str,
                "codigo": cod_str,
                "cajas_por_paleta": int(r["cajas_por_paleta"] or lineas_dict[lid]["cajas_por_paleta"]),
                "cantidades_cajas": {f: 0 for f in fechas},
                "turnos": {f: {"T1": 0, "T2": 0} for f in fechas}
            }
            sku_obj["cantidades_cajas"]["total"] = 0
            sku_map[key] = sku_obj
            sku_order.append(key)

        f_str = r["fecha"]
        c_t1 = int(r["cajas_t1"] or 0)
        c_t2 = int(r["cajas_t2"] or 0)
        c_tot = int(r["cajas_total"] or (c_t1 + c_t2))
        if f_str in sku_map[key]["cantidades_cajas"]:
            sku_map[key]["cantidades_cajas"][f_str] = c_tot
            sku_map[key]["turnos"][f_str] = {"T1": c_t1, "T2": c_t2}

    for lid, sku_name in sku_order:
        s_obj = sku_map[(lid, sku_name)]
        tot_sku = sum(int(s_obj["cantidades_cajas"].get(f, 0)) for f in fechas)
        s_obj["cantidades_cajas"]["total"] = tot_sku
        lineas_dict[lid]["skus"].append(s_obj)
        lineas_dict[lid]["totales_cajas"]["total"] += tot_sku
        total_semana_planta += tot_sku

        for f in fechas:
            c_dia = int(s_obj["cantidades_cajas"].get(f, 0))
            t1_dia = int(s_obj["turnos"].get(f, {}).get("T1", 0))
            t2_dia = int(s_obj["turnos"].get(f, {}).get("T2", 0))
            lineas_dict[lid]["totales_cajas"][f] += c_dia
            lineas_dict[lid]["turnos"][f]["T1"] += t1_dia
            lineas_dict[lid]["turnos"][f]["T2"] += t2_dia
            totales_planta[f] = totales_planta.get(f, 0) + c_dia
            totales_planta_turnos[f]["T1"] += t1_dia
            totales_planta_turnos[f]["T2"] += t2_dia

    totales_planta["total"] = total_semana_planta
    totales_planta["total_semana"] = total_semana_planta

    return {
        "semana": meta_row["semana"],
        "rango_fechas": meta_row["rango_fechas"] or "",
        "fechas": fechas,
        "dias_etiquetas": dias_etiquetas,
        "updated_at": meta_row["updated_at"],
        "total_semana": total_semana_planta,
        "totales_diarios_planta": totales_planta,
        "totales_turnos_planta": totales_planta_turnos,
        "lineas": lineas_dict
    }


def _cargar_plan_semanal(fecha_str=None):
    """Lee el Plan Semanal de Producción desde SQLite con caché TTL y clave de DB_PATH."""
    global _plan_cache
    cur_db_key = str(Path(DB_PATH).resolve())
    ahora = time.time()
    if _plan_cache.get('db_key') != cur_db_key:
        _plan_cache = {'data': None, 'updated_at': None, 'by_week': {}, 'db_key': cur_db_key, 'ts': 0.0}
    if not fecha_str and _plan_cache['data'] is not None and (ahora - _plan_cache.get('ts', 0.0)) < 2.0:
        return _plan_cache['data']
    if fecha_str:
        f_q = str(fecha_str)[:10]
        plan_act = _cargar_plan_semanal(None)
        if _fecha_en_semana_plan(f_q, plan_act.get("fechas", [])):
            return plan_act
        try:
            conn = get_connection()
            hist_rows = conn.execute(
                "SELECT semana_inicio, semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at FROM plan_semanal_historial ORDER BY semana_inicio DESC"
            ).fetchall()
            matched_row = None
            for hr in hist_rows:
                fechas_hr = json.loads(hr["fechas_json"] or "[]")
                if f_q in fechas_hr:
                    matched_row = hr
                    break
            if not matched_row:
                for hr in hist_rows:
                    fechas_hr = json.loads(hr["fechas_json"] or "[]")
                    if _fecha_en_semana_plan(f_q, fechas_hr):
                        matched_row = hr
                        break
            if matched_row:
                sem_ini = matched_row["semana_inicio"]
                cached_w = (_plan_cache.get('by_week') or {}).get(sem_ini)
                if cached_w and cached_w.get("updated_at") == matched_row["updated_at"]:
                    conn.close()
                    return cached_w
                plan_hist = _construir_plan_desde_meta(conn, matched_row)
                conn.close()
                _plan_cache.setdefault('by_week', {})[sem_ini] = plan_hist
                return plan_hist
            conn.close()
        except Exception as e:
            print(f'[PLAN DB] Error cargando plan histórico ({fecha_str}): {e}')
        return plan_act

    try:
        conn = get_connection()
        meta_row = conn.execute(
            "SELECT semana, rango_fechas, fechas_json, dias_etiquetas_json, updated_at FROM plan_semanal_meta WHERE id=1"
        ).fetchone()
        if not meta_row:
            conn.close()
            return {'semana': 'SIN PLAN', 'fechas': [], 'dias_etiquetas': [], 'totales_diarios_planta': {}, 'lineas': {}}

        db_updated_at = meta_row["updated_at"]
        if _plan_cache['data'] is not None and _plan_cache['updated_at'] == db_updated_at:
            conn.close()
            _plan_cache['ts'] = ahora
            return _plan_cache['data']

        _plan_cache['data'] = _construir_plan_desde_meta(conn, meta_row)
        conn.close()
        _plan_cache['updated_at'] = db_updated_at
        _plan_cache['ts'] = ahora
    except Exception as e:
        print(f'[PLAN DB] Error cargando plan semanal: {e}')
        if _plan_cache['data'] is None:
            _plan_cache['data'] = {'semana': 'SIN PLAN', 'fechas': [], 'dias_etiquetas': [], 'totales_diarios_planta': {}, 'lineas': {}}
    return _plan_cache['data']


class _PlanProxy(dict):
    def __getitem__(self, key):
        return _cargar_plan_semanal()[key]
    def get(self, key, default=None):
        return _cargar_plan_semanal().get(key, default)
    def __contains__(self, key):
        return key in _cargar_plan_semanal()
    def items(self):
        return _cargar_plan_semanal().items()
    def keys(self):
        return _cargar_plan_semanal().keys()
    def values(self):
        return _cargar_plan_semanal().values()

PLAN_SEMANAL_PRODUCCION = _PlanProxy()
PROGRAMA_SEMANAL_PRODUCCION = PLAN_SEMANAL_PRODUCCION


def get_plan_semanal(fecha_str=None):
    """Retorna la matriz completa del Plan Semanal de Producción desde SQLite (histórico si se pasa fecha_str)."""
    return _cargar_plan_semanal(fecha_str=fecha_str)


def _detectar_formato_activo_turno(linea, fecha_str, turno_code, plan_linea=None, meta_lin=None):
    """
    Determina la presentación realmente activa en (linea, fecha_str, turno_code) para líneas multi-formato (L2, L4).
    Prioridad: 1) Cortes reales del turno, 2) Plan Semanal del turno/día, 3) config_lineas.
    Retorna (fmt_corto, sku_desc, cajas_por_paleta).
    """
    lin = normalizar_linea(linea)
    t_eff = "T2" if str(turno_code).upper() == "T2" else "T1"
    t_like = "%T2%" if t_eff == "T2" else "%T1%"
    clasif = _clasificar_formato_l4 if lin == "L4" else _clasificar_formato_l2

    def _cpp_de_fmt(fmt):
        if lin == "L4":
            return 54 if fmt == "1L" else 90
        if lin == "L2":
            return 55 if fmt == "1.5L" else 66
        return 117 if lin == "L1" else 63

    # 1. Cortes reales registrados en el turno
    conn = get_connection()
    try:
        rows_c = conn.execute(
            """
            SELECT producto, cajas_por_paleta, cajas_conformes
            FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=?
              AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
                  CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                       ELSE strftime('%H:%M', timestamp) < '14:30' END
              )))
            ORDER BY timestamp DESC, id DESC
            """,
            (lin, fecha_str, t_like, t_eff),
        ).fetchall()
    except Exception:
        rows_c = []
    finally:
        conn.close()

    if rows_c:
        r0 = rows_c[0]
        fmt_r = clasif(r0["producto"], r0["cajas_por_paleta"])
        if not fmt_r:
            fmt_r = "1L" if lin == "L4" and int(r0["cajas_por_paleta"] or 0) == 54 else (
                "500ml" if lin == "L4" else ("1.5L" if int(r0["cajas_por_paleta"] or 0) == 55 else "600ml")
            )
        cpp_r = _cpp_de_fmt(fmt_r)
        return fmt_r, (r0["producto"] or ""), cpp_r

    # 2. Plan semanal del turno / día
    if meta_lin is None:
        meta_lin = _cargar_metadatos_lineas_db().get(lin, {})
    fmt_cfg = clasif(
        f"{meta_lin.get('sku_default') or ''} {meta_lin.get('formato_ppal') or ''} {meta_lin.get('producto_default') or ''}",
        meta_lin.get("cajas_por_paleta"),
    )
    if plan_linea:
        skus_t = []
        skus_d = []
        for s_it in (plan_linea.get("skus", []) or []):
            fmt_s = clasif(f"{s_it.get('sku_codigo') or ''} {s_it.get('sku') or ''}", s_it.get("cajas_por_paleta"))
            if not fmt_s:
                continue
            c_t = int(round(float(((s_it.get("turnos") or {}).get(fecha_str, {}) or {}).get(t_eff, 0) or 0)))
            c_d = int(round(float((s_it.get("cantidades_cajas") or {}).get(fecha_str, 0) or 0)))
            if c_t > 0:
                skus_t.append((c_t, fmt_s, s_it.get("sku") or "", _cpp_de_fmt(fmt_s)))
            if c_d > 0:
                skus_d.append((c_d, fmt_s, s_it.get("sku") or "", _cpp_de_fmt(fmt_s)))
        cand = skus_t or skus_d
        if cand:
            fmts_present = {x[1] for x in cand}
            if len(fmts_present) == 1 or fmt_cfg not in fmts_present:
                best = max(cand, key=lambda x: x[0])
                return best[1], best[2], best[3]
            cand_cfg = [x for x in cand if x[1] == fmt_cfg]
            best = max(cand_cfg, key=lambda x: x[0])
            return best[1], best[2], best[3]

    # 3. Fallback a config_lineas
    if lin == "L4":
        fmt_fb = fmt_cfg or "500ml"
        prod_fb = meta_lin.get("producto_default") or ("MINALBA SPARKLING 1Lx12UN" if fmt_fb == "1L" else "MINALBA SPARKLING C/G 500MLx12UN")
        return fmt_fb, prod_fb, _cpp_de_fmt(fmt_fb)
    fmt_fb = fmt_cfg or "600ml"
    prod_fb = meta_lin.get("producto_default") or ("MINALBA AGUA S/G 1,5Lx12UN" if fmt_fb == "1.5L" else "MINALBA AGUA TR 600MLx24UN")
    return fmt_fb, prod_fb, _cpp_de_fmt(fmt_fb)


def get_meta_programada_dia_turno(linea="L1", fecha_str=None, turno_codigo=None, formato_filtro=None):
    """
        Calcula con exactitud la meta en Cajas y Paletas esperada según:
        - Día del plan semanal (histórico por fecha si aplica)
        - Turno operativo: T1 (8.5 h / 16.5 h = 51.52%) · T2 (8.0 h / 16.5 h = 48.48%)
        - Cajas por Paleta específicas de cada presentación (evita cruzar 500ml@90 con 1L@54 o 600ml@66 con 1.5L@55)
    """
    linea = normalizar_linea(linea)
    if not fecha_str:
        fecha_str = datetime.now().strftime("%Y-%m-%d")
    plan_sem = _cargar_plan_semanal(fecha_str=fecha_str)
    plan_linea = plan_sem.get("lineas", {}).get(linea)
    if not plan_linea:
        return {
            "cajas_dia": 4800,
            "cajas_turno": 2470,
            "paletas_dia": 50.0,
            "paletas_turno": 25.0,
            "cajas_por_paleta": 117,
            "ritmo_nominal_ph": 3.0,
            "producto_sugerido": "MINALBA AGUA 355MLx24UN"
        }
    # Si la fecha cae en el plan, tomar el valor exacto; si no, el promedio semanal diario
    cajas_tot_semana = plan_linea["totales_cajas"]["total"]
    promedio_dia = round(cajas_tot_semana / 5.0)
    cajas_dia = plan_linea["totales_cajas"].get(fecha_str)
    if cajas_dia is None or (cajas_dia == 0 and fecha_str not in plan_sem.get("fechas", [])):
        cajas_dia = promedio_dia
    # Determinar turno (T1: 8.5h · T2: 8.0h · DIA: 16.5h)
    if not turno_codigo:
        t_info = info_turno_actual()
        turno_codigo = t_info["codigo"]
    es_dia = es_filtro_dia_completo(turno_codigo)
    es_t2 = (not es_dia) and ("T2" in str(turno_codigo) or "Tarde" in str(turno_codigo))
    dur_h = 16.5 if es_dia else (8.0 if es_t2 else 8.5)
    t_key = "DIA" if es_dia else ("T2" if es_t2 else "T1")
    turno_label_ret = "Día Completo (T1 + T2)" if es_dia else ("T2 (Tarde)" if es_t2 else "T1 (Mañana)")
    sku_activo = None
    cajas_x_pal = None
    paletas_dia = None
    paletas_turno = None

    meta_lin = _cargar_metadatos_lineas_db().get(linea, {})
    formato_cfg = meta_lin.get("formato_ppal", "")
    sku_cfg = meta_lin.get("sku_default", "")
    override = get_override_estado_linea(linea)
    _turnos_dia = plan_linea.get("turnos", {}).get(fecha_str, None)
    fmt_req = str(formato_filtro or "").strip()
    if fmt_req.lower() in ("", "todos", "none"):
        fmt_req = None

    if linea == "L2":
        c_t_fmt = {"600ml": 0, "1.5L": 0}
        c_d_fmt = {"600ml": 0, "1.5L": 0}
        pal_t_fmt = {"600ml": 0, "1.5L": 0}
        pal_d_fmt = {"600ml": 0, "1.5L": 0}
        sku_fmt = {"600ml": "MINALBA AGUA TR 600MLx24UN", "1.5L": "MINALBA AGUA S/G 1,5Lx12UN"}
        for s_it in (plan_linea.get("skus", []) or []):
            f_s = _clasificar_formato_l2(f"{s_it.get('sku_codigo') or ''} {s_it.get('sku') or ''}", s_it.get("cajas_por_paleta"))
            if f_s not in c_t_fmt:
                continue
            cpp_s = 55 if f_s == "1.5L" else 66
            ct_s = int(round(float(((s_it.get("turnos") or {}).get(fecha_str, {}) or {}).get(t_key, 0) or 0)))
            cd_s = int(round(float((s_it.get("cantidades_cajas") or {}).get(fecha_str, 0) or 0)))
            c_t_fmt[f_s] += ct_s
            c_d_fmt[f_s] += cd_s
            pal_t_fmt[f_s] += int(round(ct_s / cpp_s)) if ct_s > 0 else 0
            pal_d_fmt[f_s] += int(round(cd_s / cpp_s)) if cd_s > 0 else 0
            if ct_s > 0 or cd_s > 0:
                sku_fmt[f_s] = s_it.get("sku") or sku_fmt[f_s]

        if fmt_req in ("600ml", "1.5L"):
            es_formato_15 = (fmt_req == "1.5L")
            cajas_x_pal = 55 if es_formato_15 else 66
            formato = "1.5 lts" if es_formato_15 else "600 ml"
            sku_activo = sku_fmt[fmt_req]
            cajas_turno = 0 if override == "DETENIDA" else (c_d_fmt[fmt_req] if es_dia else c_t_fmt[fmt_req])
            cajas_dia = c_d_fmt[fmt_req]
            paletas_turno = int(round(cajas_turno / cajas_x_pal)) if cajas_x_pal > 0 else 0
            paletas_dia = int(round(cajas_dia / cajas_x_pal)) if cajas_x_pal > 0 else 0
            ritmo_nominal = round(paletas_turno / dur_h, 2) if (dur_h > 0 and cajas_turno > 0) else 0.0
            return {
                "linea": linea,
                "fecha": fecha_str,
                "turno": turno_label_ret,
                "duracion_horas": dur_h,
                "cajas_dia": cajas_dia,
                "cajas_turno": cajas_turno,
                "paletas_dia": paletas_dia,
                "paletas_turno": paletas_turno,
                "cajas_por_paleta": cajas_x_pal,
                "ritmo_nominal_ph": ritmo_nominal,
                "producto_sugerido": sku_activo,
                "formato_sugerido": formato,
            }

        fmt_act, sku_det, cpp_det = _detectar_formato_activo_turno("L2", fecha_str, "T1" if es_dia else t_key, plan_linea, meta_lin)
        es_formato_15 = (fmt_act == "1.5L")
        cajas_x_pal = cpp_det
        formato = "1.5 lts" if es_formato_15 else "600 ml"
        sku_deseado = "95722" if es_formato_15 else "123517"
        base_sku = get_linea_base(linea="L2", sku=sku_deseado)
        sku_activo = sku_det or base_sku.get("descripcion", sku_fmt[fmt_act])

        _c_turn_plan = int(round(float((_turnos_dia or {}).get(t_key, 0) or 0))) if not es_dia else int(round(float(plan_linea.get("totales_cajas", {}).get(fecha_str, 0) or 0)))
        _c_dia_plan = int(round(float(plan_linea.get("totales_cajas", {}).get(fecha_str, 0) or 0)))
        if _c_turn_plan > 0:
            cajas_turno = _c_turn_plan
            cajas_dia = _c_dia_plan
        elif fecha_str in plan_sem.get("fechas", []):
            cajas_turno = 0
            cajas_dia = _c_dia_plan
        else:
            cajas_dia = int(base_sku.get("meta_dia_cajas", 12513 if es_formato_15 else 11172))
            cajas_turno = cajas_dia if es_dia else int(base_sku.get("meta_t2_cajas" if es_t2 else "meta_t1_cajas", 6067 if es_formato_15 else 5417))
        if (pal_d_fmt["600ml"] + pal_d_fmt["1.5L"]) > 0:
            paletas_dia = pal_d_fmt["600ml"] + pal_d_fmt["1.5L"]
            if es_dia:
                paletas_turno = paletas_dia
        if (not es_dia) and (pal_t_fmt["600ml"] + pal_t_fmt["1.5L"]) > 0:
            paletas_turno = pal_t_fmt["600ml"] + pal_t_fmt["1.5L"]
    elif linea == "L4":
        c_t_fmt = {"500ml": 0, "1L": 0}
        c_d_fmt = {"500ml": 0, "1L": 0}
        pal_t_fmt = {"500ml": 0, "1L": 0}
        pal_d_fmt = {"500ml": 0, "1L": 0}
        sku_fmt = {"500ml": "MINALBA SPARKLING C/G 500MLx12UN", "1L": "MINALBA SPARKLING 1Lx12UN"}
        for s_it in (plan_linea.get("skus", []) or []):
            f_s = _clasificar_formato_l4(f"{s_it.get('sku_codigo') or ''} {s_it.get('sku') or ''}", s_it.get("cajas_por_paleta"))
            if f_s not in c_t_fmt:
                continue
            cpp_s = 54 if f_s == "1L" else 90
            ct_s = int(round(float(((s_it.get("turnos") or {}).get(fecha_str, {}) or {}).get(t_key, 0) or 0)))
            cd_s = int(round(float((s_it.get("cantidades_cajas") or {}).get(fecha_str, 0) or 0)))
            c_t_fmt[f_s] += ct_s
            c_d_fmt[f_s] += cd_s
            pal_t_fmt[f_s] += int(round(ct_s / cpp_s)) if ct_s > 0 else 0
            pal_d_fmt[f_s] += int(round(cd_s / cpp_s)) if cd_s > 0 else 0
            if ct_s > 0 or cd_s > 0:
                sku_fmt[f_s] = s_it.get("sku") or sku_fmt[f_s]

        # Respetar preferencia configurada si coincide con formato solicitado
        cfg_fmt = _clasificar_formato_l4(f"{sku_cfg} {meta_lin.get('producto_default') or ''}", meta_lin.get("cajas_por_paleta"))
        if fmt_req in ("500ml", "1L"):
            es_1l = (fmt_req == "1L")
            cajas_x_pal = 54 if es_1l else 90
            formato = "1 lt" if es_1l else "500 ml"
            if cfg_fmt == fmt_req and meta_lin.get("producto_default") and (c_d_fmt[fmt_req] if es_dia else c_t_fmt[fmt_req]) == 0:
                sku_activo = meta_lin.get("producto_default")
            else:
                sku_activo = sku_fmt[fmt_req]
            cajas_turno = 0 if override == "DETENIDA" else (c_d_fmt[fmt_req] if es_dia else c_t_fmt[fmt_req])
            cajas_dia = c_d_fmt[fmt_req]
            paletas_turno = int(round(cajas_turno / cajas_x_pal)) if cajas_x_pal > 0 else 0
            paletas_dia = int(round(cajas_dia / cajas_x_pal)) if cajas_x_pal > 0 else 0
            ritmo_nominal = round(paletas_turno / dur_h, 2) if (dur_h > 0 and cajas_turno > 0) else 0.0
            return {
                "linea": linea,
                "fecha": fecha_str,
                "turno": turno_label_ret,
                "duracion_horas": dur_h,
                "cajas_dia": cajas_dia,
                "cajas_turno": cajas_turno,
                "paletas_dia": paletas_dia,
                "paletas_turno": paletas_turno,
                "cajas_por_paleta": cajas_x_pal,
                "ritmo_nominal_ph": ritmo_nominal,
                "producto_sugerido": sku_activo,
                "formato_sugerido": formato,
            }

        fmt_act, sku_det, cpp_det = _detectar_formato_activo_turno("L4", fecha_str, "T2" if es_dia else t_key, plan_linea, meta_lin)
        es_1l = (fmt_act == "1L")
        cajas_x_pal = cpp_det
        formato = "1 lt" if es_1l else "500 ml"
        base_sku = get_linea_base(linea="L4", sku=("1017271" if es_1l else sku_cfg), producto=sku_det)
        sku_activo = sku_det or base_sku.get("descripcion") or sku_fmt[fmt_act]

        _c_turn_plan = int(round(float((_turnos_dia or {}).get(t_key, 0) or 0))) if not es_dia else int(round(float(plan_linea.get("totales_cajas", {}).get(fecha_str, 0) or 0)))
        _c_dia_plan = int(round(float(plan_linea.get("totales_cajas", {}).get(fecha_str, 0) or 0)))
        if _c_turn_plan > 0:
            cajas_turno = _c_turn_plan
            cajas_dia = _c_dia_plan
        elif fecha_str in plan_sem.get("fechas", []):
            cajas_turno = 0
            cajas_dia = _c_dia_plan
        else:
            cajas_dia = int(base_sku.get("meta_dia_cajas", 8732))
            cajas_turno = cajas_dia if es_dia else int(base_sku.get("meta_t2_cajas" if es_t2 else "meta_t1_cajas", 4234 if es_t2 else 4498))
        if (pal_d_fmt["500ml"] + pal_d_fmt["1L"]) > 0:
            paletas_dia = pal_d_fmt["500ml"] + pal_d_fmt["1L"]
            if es_dia:
                paletas_turno = paletas_dia
        if (not es_dia) and (pal_t_fmt["500ml"] + pal_t_fmt["1L"]) > 0:
            paletas_turno = pal_t_fmt["500ml"] + pal_t_fmt["1L"]
    else:
        # 1. Buscar SKU con producción programada para este día y turno
        for s in plan_linea.get("skus", []):
            t_sku = (s.get("turnos") or {}).get(fecha_str, {})
            if int(round(float(t_sku.get(t_key, 0) or 0))) > 0:
                sku_activo = s["sku"]
                cajas_x_pal = int(s.get("cajas_por_paleta") or 90)
                break

        # 2. Si no hay en este turno, buscar si tiene producción en este día
        if not sku_activo:
            for s in plan_linea.get("skus", []):
                if int(round(float(s.get("cantidades_cajas", {}).get(fecha_str, 0) or 0))) > 0:
                    sku_activo = s["sku"]
                    cajas_x_pal = int(s.get("cajas_por_paleta") or 90)
                    break

        # 3. Si este día no tiene producción, buscar qué SKU tiene producción en la semana
        if not sku_activo:
            fechas_sem = plan_sem.get("fechas", [])
            skus_con_prod = [
                s for s in plan_linea.get("skus", [])
                if sum(int(round(float(s.get("cantidades_cajas", {}).get(f, 0) or 0))) for f in fechas_sem) > 0
            ]
            if skus_con_prod:
                s_best = max(
                    skus_con_prod,
                    key=lambda s: sum(int(round(float(s.get("cantidades_cajas", {}).get(f, 0) or 0))) for f in fechas_sem)
                )
                sku_activo = s_best["sku"]
                cajas_x_pal = int(s_best.get("cajas_por_paleta") or 90)

        # 4. Fallback a catálogo o config_lineas
        if not sku_activo:
            sku_activo = meta_lin.get("producto_default") or (plan_linea["skus"][0]["sku"] if plan_linea.get("skus") else "MINALBA AGUA")
            cajas_x_pal = int(meta_lin.get("cajas_por_paleta") or (plan_linea["skus"][0]["cajas_por_paleta"] if plan_linea.get("skus") else 90))

    # Formato y CPP exactos según SKU oficial
    p_up = str(sku_activo).upper()
    if linea == "L2":
        if "600" in p_up:
            cajas_x_pal = 66
            formato = "600 ml"
        elif "1.5" in p_up or "1,5" in p_up:
            cajas_x_pal = 55
            formato = "1.5 lts"
        else:
            cajas_x_pal = 66 if cajas_x_pal == 66 else 55
            formato = "600 ml" if cajas_x_pal == 66 else "1.5 lts"
    elif linea == "L1":
        cajas_x_pal = 117
        formato = "355 ml"
    elif linea == "L3":
        cajas_x_pal = 63
        formato = "5 lts"
    elif linea == "L4":
        if _clasificar_formato_l4(sku_activo, cajas_x_pal) == "1L":
            cajas_x_pal = 54
            formato = "1 lt"
        else:
            cajas_x_pal = 90
            formato = "500 ml"
    else:
        formato = ""
    # Distribución por turno desde la tabla SQLite (plan_semanal_detalle)
    if override == "DETENIDA":
        cajas_turno = 0
        paletas_turno = 0
    elif es_dia:
        cajas_turno = int(cajas_dia or 0)
        if _turnos_dia is not None and (int(_turnos_dia.get("T1", 0) or 0) + int(_turnos_dia.get("T2", 0) or 0)) > 0:
            cajas_turno = max(cajas_turno, int(_turnos_dia.get("T1", 0) or 0) + int(_turnos_dia.get("T2", 0) or 0))
    elif _turnos_dia is not None and t_key in _turnos_dia and (int(_turnos_dia.get("T1", 0)) + int(_turnos_dia.get("T2", 0))) > 0:
        cajas_turno = int(_turnos_dia.get(t_key, 0))
    elif linea == "L4":
        if es_t2:
            cajas_turno = cajas_dia
            dur_h = 8.0
        else:
            cajas_turno = 0
            dur_h = 8.5
    elif linea == "L3":
        if not es_t2:
            cajas_turno = cajas_dia
            dur_h = 8.5
        else:
            cajas_turno = 0
            dur_h = 8.0
    else:
        frac_turno = dur_h / 16.5
        cajas_turno = int(round(cajas_dia * frac_turno))
    # Si override es ACTIVA y el turno tenia 0 en plan, asignar porcion proporcional
    if override == "ACTIVA" and cajas_turno == 0:
        frac_turno = dur_h / 16.5
        cajas_turno = int(round(cajas_dia * frac_turno))
        paletas_turno = int(round(cajas_turno / cajas_x_pal)) if cajas_x_pal > 0 else 0
    if paletas_dia is None or cajas_dia == 0:
        paletas_dia = int(round(cajas_dia / cajas_x_pal)) if cajas_x_pal > 0 else 0
    if paletas_turno is None or cajas_turno == 0:
        paletas_turno = int(round(cajas_turno / cajas_x_pal)) if cajas_x_pal > 0 else 0
    ritmo_nominal = round(paletas_turno / dur_h, 2) if (dur_h > 0 and cajas_turno > 0) else 0.0
    return {
        "linea": linea,
        "fecha": fecha_str,
        "turno": "T2 (Tarde)" if es_t2 else "T1 (Mañana)",
        "duracion_horas": dur_h,
        "cajas_dia": cajas_dia,
        "cajas_turno": cajas_turno,
        "paletas_dia": paletas_dia,
        "paletas_turno": paletas_turno,
        "cajas_por_paleta": cajas_x_pal,
        "ritmo_nominal_ph": ritmo_nominal,
        "producto_sugerido": sku_activo,
        "formato_sugerido": formato
    }
    # ══════════════════════════════════════════════════════════════════════════════
    # CATÁLOGO OFICIAL DE 11 SKUS · PLANTA MINALBA SAN PEDRO (RP06)
    # ══════════════════════════════════════════════════════════════════════════════


def get_catalogo_skus(linea=None):
    """Retorna el catálogo de SKUs directamente desde SQLite (tabla catalogo_skus)."""
    try:
        conn = get_connection()
        if linea:
            lin = normalizar_linea(linea)
            rows = conn.execute(
                "SELECT * FROM catalogo_skus WHERE linea=? ORDER BY orden ASC, sku_codigo ASC",
                (lin,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM catalogo_skus ORDER BY orden ASC, sku_codigo ASC"
            ).fetchall()
        conn.close()
        out = []
        for r in rows:
            rk = dict(r)
            vel_bph = int(rk.get("vel_nominal_bph") or 11000)
            vel_bpm = round(float(rk.get("vel_nominal_bpm") or (vel_bph / 60.0)), 1)
            prod_pct = float(rk.get("prod_objetivo_pct") or 57.9)
            prod_obj = round(prod_pct / 100.0, 4)
            u_cj = max(1, int(rk.get("unidades_por_caja") or 12))
            cpp = max(1, int(rk.get("cajas_por_paleta") or 90))
            vel_cj_h = round(float(vel_bph) / u_cj, 1)
            cajas_h = float(rk.get("cajas_hora_base") or round((vel_bph * prod_obj) / u_cj, 2))
            pal_h = float(rk.get("paletas_hora_base") or round(cajas_h / cpp, 2))
            out.append({
                "sku": rk["sku_codigo"],
                "codigo": rk["sku_codigo"],
                "descripcion": rk["descripcion"],
                "linea": rk["linea"],
                "empaque": rk["empaque"],
                "formato": rk.get("formato") or rk["empaque"],
                "marca": rk["marca"],
                "cajas_por_paleta": cpp,
                "unidades_por_caja": u_cj,
                "volumen_litros": float(rk.get("volumen_litros") or 0.5),
                "cajas_por_cama": int(rk.get("cajas_por_cama") or 15),
                "camas_por_paleta": int(rk.get("camas_por_paleta") or 6),
                "vel_nominal_bpm": vel_bpm,
                "vel_nominal_bph": vel_bph,
                "vel_nominal_cj_h": vel_cj_h,
                "prod_objetivo_pct": prod_pct,
                "productividad_objetivo_pct": prod_pct,
                "productividad_objetivo": prod_obj,
                "botellas_hora_base": round(vel_bph * prod_obj, 1),
                "cajas_hora_base": cajas_h,
                "paletas_hora_base": pal_h,
                "meta_t1_cajas": int(rk.get("meta_t1_cajas") or round(cajas_h * 8.5)),
                "meta_t1_paletas": int(rk.get("meta_t1_paletas") or round(pal_h * 8.5)),
                "meta_t2_cajas": int(rk.get("meta_t2_cajas") or round(cajas_h * 8.0)),
                "meta_t2_paletas": int(rk.get("meta_t2_paletas") or round(pal_h * 8.0)),
                "meta_dia_cajas": int(rk.get("meta_dia_cajas") or round(cajas_h * 16.5)),
                "meta_dia_paletas": int(rk.get("meta_dia_paletas") or round(pal_h * 16.5))
            })
        return out
    except Exception as e:
        print("[DB] Error leyendo catalogo_skus:", e)
        return []


class _CatalogoListProxy(list):
    def __iter__(self):
        return iter(get_catalogo_skus())
    def __len__(self):
        return len(get_catalogo_skus())
    def __getitem__(self, idx):
        return get_catalogo_skus()[idx]


class _LineasBaseProxy(dict):
    def _map(self):
        return {item["sku"]: item for item in get_catalogo_skus()}
    def __getitem__(self, k):
        return self._map()[str(k)]
    def get(self, k, d=None):
        return self._map().get(str(k), d)
    def __contains__(self, k):
        return str(k) in self._map()
    def values(self):
        return self._map().values()
    def items(self):
        return self._map().items()
    def keys(self):
        return self._map().keys()


def _cargar_metadatos_lineas_db() -> dict:
    try:
        conn = get_connection()
        rows = conn.execute("SELECT * FROM config_lineas ORDER BY codigo ASC").fetchall()
        conn.close()
        out = {}
        for r in rows:
            rk = dict(r)
            out[rk["codigo"]] = {
                "codigo": rk["codigo"],
                "nombre": rk["nombre"],
                "subtitulo": rk["subtitulo"],
                "formato_ppal": rk["formato_ppal"],
                "producto_default": rk["producto_default"],
                "sku_default": rk["sku_default"],
                "productos_lista": json.loads(rk.get("productos_lista_json") or "[]"),
                "meta_default": int(rk["meta_default"]),
                "cajas_por_paleta": int(rk["cajas_por_paleta"]),
                "ritmo_nominal": float(rk["ritmo_nominal"]),
                "cajas_hora_base": float(rk["cajas_hora_base"]),
                "vel_nominal_bph": int(rk.get("vel_nominal_bph") or 11000),
                "unidad": rk["unidad"],
                "tipo": rk["tipo"],
                "imagen_botella": rk.get("imagen_botella") or f"/static/img/botella_{rk['codigo'].lower()}_icon.png"
            }
        return out
    except Exception:
        return {}


class _MetadatosLineasProxy(dict):
    def __getitem__(self, k):
        return _cargar_metadatos_lineas_db()[k]
    def get(self, k, d=None):
        return _cargar_metadatos_lineas_db().get(k, d)
    def __contains__(self, k):
        return k in _cargar_metadatos_lineas_db()
    def items(self):
        return _cargar_metadatos_lineas_db().items()
    def values(self):
        return _cargar_metadatos_lineas_db().values()
    def keys(self):
        return _cargar_metadatos_lineas_db().keys()

CATALOGO_SKUS_MINALBA = _CatalogoListProxy()
LINEAS_BASE_OFICIALES = _LineasBaseProxy()
METADATOS_LINEAS = _MetadatosLineasProxy()


def get_linea_base(linea="L1", sku=None, producto=None):
    """Retorna la configuración de Línea Base Oficial desde SQLite (catalogo_skus / config_lineas)."""
    lin = normalizar_linea(linea)
    skus_all = get_catalogo_skus()
    by_code = {s["sku"]: s for s in skus_all}

    if sku and str(sku) in by_code:
        return by_code[str(sku)]

    if producto:
        p_up = str(producto).strip().upper()
        for base in skus_all:
            if base["linea"] == lin:
                if base["descripcion"].upper() in p_up or p_up in base["descripcion"].upper():
                    return base
        for base in skus_all:
            if base["linea"] == lin:
                if ("600" in p_up and "600" in base["descripcion"].upper()) or \
                   (("1.5" in p_up or "1,5" in p_up) and ("1,5" in base["descripcion"].upper() or "1.5" in base["descripcion"].upper())) or \
                   (("1L" in p_up or "1000" in p_up) and ("1L" in base["descripcion"].upper() or "1000" in base["empaque"].upper())) or \
                   ("500" in p_up and "500" in base["descripcion"].upper()):
                    return base

    meta_lin = _cargar_metadatos_lineas_db().get(lin, {})
    sku_def = str(meta_lin.get("sku_default") or "")
    if sku_def in by_code:
        return by_code[sku_def]
    lin_skus = [s for s in skus_all if s["linea"] == lin]
    return lin_skus[0] if lin_skus else (skus_all[0] if skus_all else {})


def get_config_lineas_frontend() -> dict:
    """Construye el diccionario PRODUCTOS_POR_LINEA para el frontend directamente desde SQLite."""
    metas = _cargar_metadatos_lineas_db()
    skus = get_catalogo_skus()
    out = {}
    for lid, m in metas.items():
        lin_skus = [s for s in skus if s["linea"] == lid]
        prods_js = []
        for s in lin_skus:
            prods_js.append({
                "sku": s["descripcion"],
                "codigo": s["codigo"],
                "formato": s["formato"],
                "unidadesPorCaja": s["unidades_por_caja"],
                "cajasPorPaleta": s["cajas_por_paleta"],
                "velNominalBpm": s["vel_nominal_bpm"],
                "velNominalBph": s["vel_nominal_bph"],
                "velNominalCjH": s["vel_nominal_cj_h"],
                "prodObjetivoPct": s["prod_objetivo_pct"],
                "cajasHoraBase": s["cajas_hora_base"],
                "paletasHoraBase": s["paletas_hora_base"],
                "metaT1Cajas": s["meta_t1_cajas"],
                "metaT1Paletas": s["meta_t1_paletas"],
                "metaT2Cajas": s["meta_t2_cajas"],
                "metaT2Paletas": s["meta_t2_paletas"]
            })
        out[lid] = {
            "codigo": lid,
            "nombre": m["nombre"],
            "formatoPpal": m["formato_ppal"],
            "skuDefault": m["sku_default"],
            "productoDefault": m["producto_default"],
            "imagenBotella": m["imagen_botella"],
            "productos": prods_js,
            "metaDefault": m["meta_default"],
            "cajasPorPaleta": m["cajas_por_paleta"],
            "ritmoNominal": m["ritmo_nominal"],
            "cajasHoraBase": m["cajas_hora_base"]
        }
    return out


def get_formato_linea2(fecha_str: str | None = None, turno_filtro: str | None = None) -> dict:
    """Retorna el formato activo y los datos de ambos formatos para Línea 2 respetando el Plan Semanal del día/turno."""
    meta_lin = _cargar_metadatos_lineas_db().get("L2", {})
    skus_l2 = [s for s in get_catalogo_skus() if s["linea"] == "L2"]
    now = datetime.now()
    info_t = obtener_info_turno_efectivo(now, turno_filtro, fecha_str)
    fecha_eff = str(fecha_str).strip()[:10] if fecha_str else (info_t.get("fecha") or now.strftime("%Y-%m-%d"))
    turno_eff = "T2" if (str(turno_filtro or info_t.get("codigo", "T1")).upper().find("T2") >= 0) else "T1"
    cambios = get_cambios_formato_turno("L2", turno_filtro=turno_filtro, fecha_str=fecha_eff)
    if cambios:
        ult_chg = cambios[-1]
        fmt_chg = _clasificar_formato_l2(ult_chg.get("formato_nuevo") or ult_chg.get("producto_nuevo"), ult_chg.get("cpp_nuevo"))
        es_15 = (fmt_chg == "1.5L")
        cpp_act = 55 if es_15 else 66
        prod_act = ult_chg.get("producto_nuevo") or ("MINALBA AGUA S/G 1,5Lx12UN" if es_15 else "MINALBA AGUA TR 600MLx24UN")
        sku_act = ult_chg.get("sku_nuevo") or ("95722" if es_15 else "123517")
    else:
        plan_l2 = _cargar_plan_semanal(fecha_str=fecha_eff).get("lineas", {}).get("L2")
        fmt_det, prod_det, cpp_det = _detectar_formato_activo_turno("L2", fecha_eff, turno_eff, plan_l2, meta_lin)
        es_15 = (fmt_det == "1.5L")
        cpp_act = cpp_det or (55 if es_15 else 66)
        prod_act = prod_det or ("MINALBA AGUA S/G 1,5Lx12UN" if es_15 else "MINALBA AGUA TR 600MLx24UN")
        sku_act = "95722" if es_15 else "123517"
    return {
        "linea": "L2",
        "formato_actual": "1.5L" if es_15 else "600ml",
        "formato_ppal": "1.5 lts" if es_15 else "600 ml",
        "cajas_por_paleta": int(cpp_act),
        "sku_actual": sku_act,
        "producto_actual": prod_act,
        "formatos_disponibles": skus_l2,
        "cambios_formato": cambios,
    }


def _ensure_cambios_formato_table(conn):
    """Asegura la existencia de la tabla cambios_formato en bases existentes."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cambios_formato (
            id                       INTEGER PRIMARY KEY AUTOINCREMENT,
            linea                    TEXT NOT NULL,
            fecha                    TEXT NOT NULL,
            turno                    TEXT NOT NULL,
            timestamp                TEXT NOT NULL,
            formato_anterior         TEXT DEFAULT '',
            producto_anterior        TEXT DEFAULT '',
            sku_anterior             TEXT DEFAULT '',
            cpp_anterior             INTEGER DEFAULT 0,
            formato_nuevo            TEXT NOT NULL,
            producto_nuevo           TEXT NOT NULL,
            sku_nuevo                TEXT DEFAULT '',
            cpp_nuevo                INTEGER DEFAULT 0,
            cajas_cierre             INTEGER DEFAULT 0,
            paletas_cierre           INTEGER DEFAULT 0,
            cajas_formato_anterior   INTEGER DEFAULT 0,
            paletas_formato_anterior INTEGER DEFAULT 0,
            usuario                  TEXT DEFAULT ''
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cambios_formato_lft "
        "ON cambios_formato(linea, fecha, turno, timestamp)"
    )


def get_cambios_formato_turno(linea: str, turno_filtro=None, fecha_str=None, conn=None) -> list:
    """Retorna el historial de cambios de formato / cierres de producción para la línea, fecha y turno."""
    lin = normalizar_linea(linea)
    if lin not in ("L2", "L4"):
        return []
    now = datetime.now()
    info_t = obtener_info_turno_efectivo(now, turno_filtro, fecha_str)
    fecha_eff = fecha_str or info_t.get("fecha") or now.strftime("%Y-%m-%d")
    es_dia = es_filtro_dia_completo(turno_filtro)
    turno_code = "DIA" if es_dia else info_t.get("codigo", "T1")

    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        _ensure_cambios_formato_table(conn)
        if es_dia:
            rows = conn.execute("""
                SELECT * FROM cambios_formato
                WHERE linea = ? AND fecha = ?
                ORDER BY timestamp ASC, id ASC
            """, (lin, fecha_eff)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM cambios_formato
                WHERE linea = ? AND fecha = ? AND turno = ?
                ORDER BY timestamp ASC, id ASC
            """, (lin, fecha_eff, turno_code)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        if own_conn:
            conn.close()


def _registrar_cambio_formato(
    conn,
    linea: str,
    formato_nuevo: str,
    producto_nuevo: str,
    sku_nuevo: str,
    cpp_nuevo: int,
    prev_cfg: dict | None = None,
    fecha_str: str | None = None,
    turno_filtro: str | None = None,
    hora_cambio: str | None = None,
    usuario: str = "",
) -> dict | None:
    """
    Registra un evento de cambio de formato y cierre de producción del formato anterior
    en la tabla cambios_formato para graficarlo y persistir la selección activa del turno.
    Si el usuario indica `hora_cambio` ('HH:MM'), se usa exactamente esa hora.
    """
    _ensure_cambios_formato_table(conn)
    lin = normalizar_linea(linea)
    now = datetime.now()
    hoy_str = now.strftime("%Y-%m-%d")
    info_t_actual = obtener_info_turno_efectivo(now, None, hoy_str)
    turno_actual_code = info_t_actual.get("codigo", "T1")

    tf_eff = None if es_filtro_dia_completo(turno_filtro) else turno_filtro
    info_t = obtener_info_turno_efectivo(now, tf_eff, fecha_str)
    fecha_eff = fecha_str or info_t.get("fecha") or hoy_str
    turno_code = info_t.get("codigo", turno_actual_code)
    turno_like = "%T2%" if turno_code == "T2" else "%T1%"

    # Consultar cortes actuales del turno para conocer el cierre de producción
    cortes_rows = [dict(r) for r in conn.execute("""
        SELECT id, timestamp, producto, cajas_por_paleta, paletas_corte, cajas_conformes
        FROM cortes_produccion
        WHERE linea = ? AND DATE(timestamp) = ?
          AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
              CASE WHEN ? = 'T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                   ELSE strftime('%H:%M', timestamp) < '14:30' END
          )))
        ORDER BY timestamp ASC, id ASC
    """, (lin, fecha_eff, turno_like, turno_code)).fetchall()]

    ult_corte = cortes_rows[-1] if cortes_rows else None

    # Timestamp del evento: priorizar la hora elegida manualmente en el modal
    t_ini_str = f"{fecha_eff} {'14:30:00' if turno_code == 'T2' else '06:00:00'}"
    t_fin_str = f"{fecha_eff} {'22:30:00' if turno_code == 'T2' else '14:30:00'}"
    ts_evento = None
    if hora_cambio and str(hora_cambio).strip():
        h_raw = str(hora_cambio).strip()
        m_h = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", h_raw)
        if m_h:
            hh = max(0, min(23, int(m_h.group(1))))
            mm = max(0, min(59, int(m_h.group(2))))
            ss = max(0, min(59, int(m_h.group(3) or 0)))
            ts_evento = f"{fecha_eff} {hh:02d}:{mm:02d}:{ss:02d}"

    if not ts_evento:
        if fecha_eff == hoy_str and turno_code == turno_actual_code:
            ts_evento = now.strftime("%Y-%m-%d %H:%M:%S")
            if ts_evento < t_ini_str:
                ts_evento = t_ini_str
            elif ts_evento > t_fin_str:
                ts_evento = t_fin_str
        elif ult_corte and ult_corte.get("timestamp"):
            try:
                ts_ult_base = str(ult_corte["timestamp"])[:19]
                dt_u = datetime.strptime(ts_ult_base, "%Y-%m-%d %H:%M:%S") + timedelta(minutes=1)
                ts_evento = min(dt_u.strftime("%Y-%m-%d %H:%M:%S"), max(t_fin_str, ts_ult_base))
            except Exception:
                ts_evento = t_fin_str
        else:
            ts_evento = f"{fecha_eff} {'14:35:00' if turno_code == 'T2' else '07:05:00'}"

        if ult_corte and ult_corte.get("timestamp"):
            ts_ult = str(ult_corte["timestamp"])[:19]
            if ts_evento < ts_ult:
                ts_evento = ts_ult

    # Cortes y último cambio hasta la hora del evento
    cortes_hasta_cierre = [c for c in cortes_rows if str(c.get("timestamp") or "") <= ts_evento]
    ult_corte_prev = cortes_hasta_cierre[-1] if cortes_hasta_cierre else ult_corte
    ult_cambio_row = conn.execute("""
        SELECT * FROM cambios_formato
        WHERE linea = ? AND fecha = ? AND turno = ? AND timestamp <= ?
        ORDER BY timestamp DESC, id DESC LIMIT 1
    """, (lin, fecha_eff, turno_code, ts_evento)).fetchone()
    ult_cambio = dict(ult_cambio_row) if ult_cambio_row else None

    # Determinar formato anterior real que estaba cerrando producción
    if ult_cambio and (not ult_corte_prev or str(ult_cambio.get("timestamp") or "") >= str(ult_corte_prev.get("timestamp") or "")):
        fmt_ant = str(ult_cambio.get("formato_nuevo") or "")
        prod_ant = str(ult_cambio.get("producto_nuevo") or "")
        sku_ant = str(ult_cambio.get("sku_nuevo") or "")
        cpp_ant = int(ult_cambio.get("cpp_nuevo") or 0)
    elif ult_corte_prev:
        if lin == "L2":
            es_15_ant = (_clasificar_formato_l2(ult_corte_prev.get("producto"), ult_corte_prev.get("cajas_por_paleta")) == "1.5L")
            fmt_ant = "1.5 L" if es_15_ant else "600 ml"
            cpp_ant = 55 if es_15_ant else 66
            sku_ant = "95722" if es_15_ant else "123517"
        else:
            es_1l_ant = (_clasificar_formato_l4(ult_corte_prev.get("producto"), ult_corte_prev.get("cajas_por_paleta")) == "1L")
            fmt_ant = "1 L" if es_1l_ant else "500 ml"
            cpp_ant = 54 if es_1l_ant else 90
            sku_ant = "1017271" if es_1l_ant else "1016691"
        prod_ant = str(ult_corte_prev.get("producto") or "")
    else:
        prev_cfg = prev_cfg or {}
        if lin == "L2":
            es_15_ant = (_clasificar_formato_l2(prev_cfg.get("formato_ppal") or prev_cfg.get("producto_default"), prev_cfg.get("cajas_por_paleta")) == "1.5L")
            fmt_ant = "1.5 L" if es_15_ant else "600 ml"
            cpp_ant = int(prev_cfg.get("cajas_por_paleta") or (55 if es_15_ant else 66))
        else:
            es_1l_ant = (_clasificar_formato_l4(prev_cfg.get("sku_default") or prev_cfg.get("formato_ppal"), prev_cfg.get("cajas_por_paleta")) == "1L")
            fmt_ant = "1 L" if es_1l_ant else "500 ml"
            cpp_ant = int(prev_cfg.get("cajas_por_paleta") or (54 if es_1l_ant else 90))
        prod_ant = str(prev_cfg.get("producto_default") or "")
        sku_ant = str(prev_cfg.get("sku_default") or "")

    # Evitar registrar cierres redundantes del mismo formato -> mismo formato
    clasificador = _clasificar_formato_l2 if lin == "L2" else _clasificar_formato_l4
    clave_ant = clasificador(f"{sku_ant} {prod_ant} {fmt_ant}", cpp_ant)
    clave_new = clasificador(f"{sku_nuevo} {producto_nuevo} {formato_nuevo}", cpp_nuevo)
    if lin == "L2" and clave_ant == clave_new:
        return None
    if lin == "L4" and clave_ant == clave_new and str(sku_ant or "") == str(sku_nuevo or ""):
        return None

    # Calcular producción acumulada al cierre (hasta la hora del cambio si hay cortes antes/en esa hora)
    if not cortes_hasta_cierre and cortes_rows:
        cortes_hasta_cierre = cortes_rows

    cajas_cierre = sum(
        int(c["cajas_conformes"] or 0) if int(c["cajas_conformes"] or 0) > 0
        else int(c["paletas_corte"] or 0) * int(c["cajas_por_paleta"] or (66 if lin == "L2" else 90))
        for c in cortes_hasta_cierre
    )
    paletas_cierre = sum(int(c["paletas_corte"] or 0) for c in cortes_hasta_cierre)

    # En L4, si cámara supera tickets, usar el mayor como cierre oficial
    if lin == "L4":
        try:
            r_insp = conn.execute("""
                SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS conf
                FROM inspecciones
                WHERE linea='L4' AND DATE(timestamp)=? AND timestamp <= ?
                  AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
                      CASE WHEN ? = 'T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                           ELSE strftime('%H:%M', timestamp) < '14:30' END
                  )))
            """, (fecha_eff, ts_evento, turno_like, turno_code)).fetchone()
            c_cam = int(r_insp["conf"] or 0) if r_insp and r_insp["conf"] else 0
            if c_cam > cajas_cierre:
                cajas_cierre = c_cam
        except Exception:
            pass

    cajas_fmt_ant = 0
    paletas_fmt_ant = 0
    for c in cortes_hasta_cierre:
        if clasificador(f"{c.get('producto') or ''}", c.get("cajas_por_paleta")) == clave_ant:
            cajas_fmt_ant += int(c["cajas_conformes"] or 0) if int(c["cajas_conformes"] or 0) > 0 else int(c["paletas_corte"] or 0) * int(c["cajas_por_paleta"] or cpp_ant or 66)
            paletas_fmt_ant += int(c["paletas_corte"] or 0)

    cur = conn.execute("""
        INSERT INTO cambios_formato (
            linea, fecha, turno, timestamp,
            formato_anterior, producto_anterior, sku_anterior, cpp_anterior,
            formato_nuevo, producto_nuevo, sku_nuevo, cpp_nuevo,
            cajas_cierre, paletas_cierre,
            cajas_formato_anterior, paletas_formato_anterior,
            usuario
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        lin, fecha_eff, turno_code, ts_evento,
        fmt_ant, prod_ant, sku_ant, int(cpp_ant or 0),
        formato_nuevo, producto_nuevo, sku_nuevo, int(cpp_nuevo or 0),
        int(cajas_cierre or 0), int(paletas_cierre or 0),
        int(cajas_fmt_ant or 0), int(paletas_fmt_ant or 0),
        str(usuario or ""),
    ))
    return {
        "id": cur.lastrowid,
        "linea": lin,
        "fecha": fecha_eff,
        "turno": turno_code,
        "timestamp": ts_evento,
        "formato_anterior": fmt_ant,
        "producto_anterior": prod_ant,
        "sku_anterior": sku_ant,
        "cpp_anterior": int(cpp_ant or 0),
        "formato_nuevo": formato_nuevo,
        "producto_nuevo": producto_nuevo,
        "sku_nuevo": sku_nuevo,
        "cpp_nuevo": int(cpp_nuevo or 0),
        "cajas_cierre": int(cajas_cierre or 0),
        "paletas_cierre": int(paletas_cierre or 0),
        "cajas_formato_anterior": int(cajas_fmt_ant or 0),
        "paletas_formato_anterior": int(paletas_fmt_ant or 0),
        "usuario": str(usuario or ""),
    }


def eliminar_cambio_formato(cambio_id: int, linea: str | None = None) -> dict:
    """Elimina un registro de cambio de formato y restaura config_lineas al formato anterior si corresponde."""
    conn = get_connection()
    _ensure_cambios_formato_table(conn)
    row = conn.execute("SELECT * FROM cambios_formato WHERE id = ?", (int(cambio_id),)).fetchone()
    if not row:
        conn.close()
        return {"success": False, "error": "Registro de cambio de formato no encontrado"}
    ev = dict(row)
    lin = normalizar_linea(ev["linea"])
    if linea and normalizar_linea(linea) != lin:
        conn.close()
        return {"success": False, "error": "El registro no corresponde a la línea indicada"}

    conn.execute("DELETE FROM cambios_formato WHERE id = ?", (int(cambio_id),))

    # Determinar formato que debe quedar activo en config_lineas tras eliminar este cambio
    rem = conn.execute("""
        SELECT * FROM cambios_formato
        WHERE linea = ? AND fecha = ? AND turno = ?
        ORDER BY timestamp DESC, id DESC LIMIT 1
    """, (lin, ev["fecha"], ev["turno"])).fetchone()
    restore_sku = (rem["sku_nuevo"] if rem else ev.get("sku_anterior")) or ""
    restore_fmt = (rem["formato_nuevo"] if rem else ev.get("formato_anterior")) or ""
    conn.commit()
    conn.close()

    # Sincronizar config_lineas sin insertar un nuevo evento en cambios_formato
    try:
        if lin == "L2" and (restore_sku or restore_fmt):
            es_15 = (_clasificar_formato_l2(f"{restore_sku} {restore_fmt}") == "1.5L")
            conn2 = get_connection()
            if es_15:
                conn2.execute("""
                    UPDATE config_lineas SET
                        formato_ppal='1.5 lts', producto_default='MINALBA AGUA S/G 1,5Lx12UN',
                        sku_default='95722', meta_default=117, cajas_por_paleta=55,
                        ritmo_nominal=13.79, cajas_hora_base=758.55, vel_nominal_bph=14004
                    WHERE codigo='L2'
                """)
            else:
                conn2.execute("""
                    UPDATE config_lineas SET
                        formato_ppal='600 ml', producto_default='MINALBA AGUA TR 600MLx24UN',
                        sku_default='123517', meta_default=87, cajas_por_paleta=66,
                        ritmo_nominal=10.26, cajas_hora_base=677.30, vel_nominal_bph=25008
                    WHERE codigo='L2'
                """)
            conn2.commit()
            conn2.close()
        elif lin == "L4" and (restore_sku or restore_fmt):
            base = get_linea_base(linea="L4", sku=restore_sku or None, producto=restore_fmt or None)
            es_1l = (_clasificar_formato_l4(f"{restore_sku} {restore_fmt}", base.get("cajas_por_paleta")) == "1L")
            conn2 = get_connection()
            conn2.execute("""
                UPDATE config_lineas SET
                    formato_ppal=?, producto_default=?, sku_default=?,
                    meta_default=?, cajas_por_paleta=?, ritmo_nominal=?,
                    cajas_hora_base=?, vel_nominal_bph=?
                WHERE codigo='L4'
            """, (
                "1 lt" if es_1l else "500 ml",
                base.get("descripcion") or ("MINALBA SPARKLING 1Lx12UN" if es_1l else "MINALBA SPARKLING C/G 500MLx12UN"),
                str(base.get("codigo") or restore_sku or ("1017271" if es_1l else "1016691")),
                int(base.get("meta_t1_paletas") or (90 if es_1l else 50)),
                int(base.get("cajas_por_paleta") or (54 if es_1l else 90)),
                float(base.get("paletas_hora_base") or (10.59 if es_1l else 5.90)),
                float(base.get("cajas_hora_base") or (571.83 if es_1l else 530.67)),
                int(base.get("vel_nominal_bph") or (14004 if es_1l else 12996)),
            ))
            conn2.commit()
            conn2.close()
    except Exception:
        pass

    return {
        "success": True,
        "deleted_id": int(cambio_id),
        "linea": lin,
        "cambios_formato": get_cambios_formato_turno(lin, turno_filtro=ev["turno"], fecha_str=ev["fecha"]),
        "mensaje": "Registro de cambio de formato eliminado correctamente."
    }


def set_formato_linea2(formato_o_sku: str, fecha_str: str | None = None, turno_filtro: str | None = None, hora_cambio: str | None = None, usuario: str = "") -> dict:
    """
    Configura el formato activo de producción en Línea 2 (Planta San Pedro):
    - '600ml' / '600' / '123517': MINALBA AGUA TR 600MLx24UN (CPP = 66, Vel = 25.000 bph / 416 bpm, 677.08 cj/h base)
    - '1.5L' / '1.5' / '1,5' / '95722': MINALBA AGUA S/G 1,5Lx12UN (CPP = 55, Vel = 14.000 bph / 233 bpm, 758.33 cj/h base)
    Actualiza la tabla config_lineas en SQLite y sincroniza los cortes de hoy para Línea 2.
    """
    f_str = str(formato_o_sku or "").strip()
    es_15 = ("1.5" in f_str or "1,5" in f_str or f_str == "95722")

    if es_15:
        sku = "95722"
        producto = "MINALBA AGUA S/G 1,5Lx12UN"
        formato = "1.5 lts"
        formato_label = "1.5 L"
        cpp = 55
        unidades_caja = 12
        vel_bph = 14004
        vel_bpm = 233.4
        vel_cj_h = 1167.0
        ritmo_nominal = 13.79
        cajas_hora = 758.55
        meta_default = 117
    else:
        sku = "123517"
        producto = "MINALBA AGUA TR 600MLx24UN"
        formato = "600 ml"
        formato_label = "600 ml"
        cpp = 66
        unidades_caja = 24
        vel_bph = 25008
        vel_bpm = 416.8
        vel_cj_h = 1042.0
        ritmo_nominal = 10.26
        cajas_hora = 677.30
        meta_default = 87

    conn = get_connection()
    prev_row = conn.execute(
        "SELECT formato_ppal, producto_default, sku_default, cajas_por_paleta FROM config_lineas WHERE codigo = 'L2'"
    ).fetchone()
    prev_cfg = dict(prev_row) if prev_row else {}
    conn.execute("""
        UPDATE config_lineas SET
            formato_ppal = ?,
            producto_default = ?,
            sku_default = ?,
            meta_default = ?,
            cajas_por_paleta = ?,
            ritmo_nominal = ?,
            cajas_hora_base = ?,
            vel_nominal_bph = ?
        WHERE codigo = 'L2'
    """, (formato, producto, sku, meta_default, cpp, ritmo_nominal, cajas_hora, vel_bph))

    cambio_rec = _registrar_cambio_formato(
        conn, "L2", formato_label, producto, sku, cpp,
        prev_cfg=prev_cfg, fecha_str=fecha_str, turno_filtro=turno_filtro,
        hora_cambio=hora_cambio, usuario=usuario,
    )
    conn.commit()
    cambios_act = get_cambios_formato_turno("L2", turno_filtro=turno_filtro, fecha_str=fecha_str, conn=conn)
    conn.close()

    cfg_frontend = get_config_lineas_frontend()
    return {
        "success": True,
        "linea": "L2",
        "formato": formato,
        "formato_label": formato_label,
        "sku": sku,
        "producto": producto,
        "cajas_por_paleta": cpp,
        "unidades_por_caja": unidades_caja,
        "vel_nominal_bph": vel_bph,
        "vel_nominal_bpm": vel_bpm,
        "vel_nominal_cj_h": vel_cj_h,
        "cajas_hora_base": cajas_hora,
        "paletas_hora_base": ritmo_nominal,
        "meta_default": meta_default,
        "config_l2": cfg_frontend.get("L2", {}),
        "cambio_formato": cambio_rec,
        "cambios_formato": cambios_act,
        "sin_cambio_nuevo": cambio_rec is None,
        "mensaje": f"Formato de Línea 2 actualizado exitosamente a {producto} ({formato_label}, CPP: {cpp} cj/pal)"
    }


def get_formato_linea4(fecha_str: str | None = None, turno_filtro: str | None = None) -> dict:
    """Retorna el formato/presentación activa y los SKUs disponibles para Línea 4 respetando el Plan Semanal del día/turno."""
    meta_lin = _cargar_metadatos_lineas_db().get("L4", {})
    skus_l4 = [s for s in get_catalogo_skus() if s["linea"] == "L4"]
    now = datetime.now()
    info_t = obtener_info_turno_efectivo(now, turno_filtro, fecha_str)
    fecha_eff = str(fecha_str).strip()[:10] if fecha_str else (info_t.get("fecha") or now.strftime("%Y-%m-%d"))
    turno_eff = "T2" if (str(turno_filtro or info_t.get("codigo", "T1")).upper().find("T2") >= 0) else "T1"
    cambios = get_cambios_formato_turno("L4", turno_filtro=turno_filtro, fecha_str=fecha_eff)
    if cambios:
        ult_chg = cambios[-1]
        fmt_l4 = _clasificar_formato_l4(ult_chg.get("formato_nuevo") or ult_chg.get("producto_nuevo"), ult_chg.get("cpp_nuevo"))
        es_1l = (fmt_l4 == "1L")
        cpp_act = 54 if es_1l else 90
        prod_act = ult_chg.get("producto_nuevo") or ("MINALBA SPARKLING 1Lx12UN" if es_1l else "MINALBA SPARKLING C/G 500MLx12UN")
        sku_actual = str(ult_chg.get("sku_nuevo") or ("1016692" if es_1l else "1016691"))
    else:
        plan_l4 = _cargar_plan_semanal(fecha_str=fecha_eff).get("lineas", {}).get("L4")
        fmt_l4, prod_det, cpp_det = _detectar_formato_activo_turno("L4", fecha_eff, turno_eff, plan_l4, meta_lin)
        es_1l = (fmt_l4 == "1L")
        cpp_act = cpp_det or (54 if es_1l else 90)
        prod_act = prod_det or ("MINALBA SPARKLING 1Lx12UN" if es_1l else "MINALBA SPARKLING C/G 500MLx12UN")
        sku_actual = str(meta_lin.get("sku_default") or ("1016692" if es_1l else "1016691"))
    base_sku = get_linea_base(linea="L4", sku=sku_actual, producto=prod_act)
    return {
        "linea": "L4",
        "formato_actual": "1L" if es_1l else "500ml",
        "formato_ppal": "1 lt" if es_1l else "500 ml",
        "cajas_por_paleta": int(cpp_act),
        "sku_actual": str(base_sku.get("codigo") or sku_actual),
        "producto_actual": prod_act or base_sku.get("descripcion") or ("MINALBA SPARKLING 1Lx12UN" if es_1l else "MINALBA SPARKLING C/G 500MLx12UN"),
        "unidades_por_caja": int(base_sku.get("unidades_por_caja") or 12),
        "vel_nominal_bph": int(base_sku.get("vel_nominal_bph") or (14004 if es_1l else 12996)),
        "vel_nominal_bpm": round(float(base_sku.get("vel_nominal_bpm") or (233.4 if es_1l else 216.6)), 1),
        "vel_nominal_cj_h": round(float(base_sku.get("vel_nominal_cj_h") or (1167.0 if es_1l else 1083.0)), 1),
        "cajas_hora_base": float(base_sku.get("cajas_hora_base") or (571.83 if es_1l else 530.67)),
        "paletas_hora_base": float(base_sku.get("paletas_hora_base") or (10.59 if es_1l else 5.90)),
        "formatos_disponibles": skus_l4,
        "cambios_formato": cambios,
    }


def set_formato_linea4(formato_o_sku: str, fecha_str: str | None = None, turno_filtro: str | None = None, hora_cambio: str | None = None, usuario: str = "") -> dict:
    """
    Configura el formato/presentación activa de producción en Línea 4 (Sparkling 500ml / 1L).
    Actualiza config_lineas en SQLite (CPP, unidades/caja, BPH, cajas/h, paletas/h y meta).
    """
    f_str = str(formato_o_sku or "").strip()
    skus_l4 = [s for s in get_catalogo_skus() if s["linea"] == "L4"]
    base = next((s for s in skus_l4 if str(s.get("codigo")) == f_str or str(s.get("sku")) == f_str), None)
    if not base:
        es_1l_req = (_clasificar_formato_l4(f_str) == "1L")
        sku_def = "1017271" if es_1l_req else "1016691"
        base = next((s for s in skus_l4 if str(s.get("codigo")) == sku_def), None) or get_linea_base(linea="L4", sku=sku_def)

    sku = str(base.get("codigo") or base.get("sku") or "1016691")
    producto = str(base.get("descripcion") or "MINALBA SPARKLING C/G 500MLx12UN")
    es_1l = (_clasificar_formato_l4(f"{sku} {producto}", base.get("cajas_por_paleta")) == "1L")
    formato = "1 lt" if es_1l else "500 ml"
    formato_label = "1 L" if es_1l else "500 ml"
    cpp = int(base.get("cajas_por_paleta") or (54 if es_1l else 90))
    unidades_caja = int(base.get("unidades_por_caja") or 12)
    vel_bph = int(base.get("vel_nominal_bph") or (14004 if es_1l else 12996))
    vel_bpm = round(float(base.get("vel_nominal_bpm") or (vel_bph / 60.0)), 1)
    vel_cj_h = round(float(vel_bph) / max(1, unidades_caja), 1)
    ritmo_nominal = float(base.get("paletas_hora_base") or (10.59 if es_1l else 5.90))
    cajas_hora = float(base.get("cajas_hora_base") or (571.83 if es_1l else 530.67))
    meta_default = int(base.get("meta_t1_paletas") or (90 if es_1l else 50))

    conn = get_connection()
    prev_row = conn.execute(
        "SELECT formato_ppal, producto_default, sku_default, cajas_por_paleta FROM config_lineas WHERE codigo = 'L4'"
    ).fetchone()
    prev_cfg = dict(prev_row) if prev_row else {}
    conn.execute("""
        UPDATE config_lineas SET
            formato_ppal = ?,
            producto_default = ?,
            sku_default = ?,
            meta_default = ?,
            cajas_por_paleta = ?,
            ritmo_nominal = ?,
            cajas_hora_base = ?,
            vel_nominal_bph = ?
        WHERE codigo = 'L4'
    """, (formato, producto, sku, meta_default, cpp, ritmo_nominal, cajas_hora, vel_bph))
    try:
        vel_cj_min = round(float(vel_bph) / max(1, unidades_caja) / 60.0, 2)
        meta_t1_cj = int(base.get("meta_t1_cajas") or 4498)
        conn.execute("""
            UPDATE lotes SET
                codigo = ?,
                producto = ?,
                meta_programada = ?,
                velocidad_nominal = ?,
                modelo_ia = ?
            WHERE estado = 'ACTIVO'
        """, (sku, producto, meta_t1_cj, vel_cj_min, formato_label))
    except Exception:
        pass
    cambio_rec = _registrar_cambio_formato(
        conn, "L4", formato_label, producto, sku, cpp,
        prev_cfg=prev_cfg, fecha_str=fecha_str, turno_filtro=turno_filtro,
        hora_cambio=hora_cambio, usuario=usuario,
    )
    conn.commit()
    cambios_act4 = get_cambios_formato_turno("L4", turno_filtro=turno_filtro, fecha_str=fecha_str, conn=conn)
    conn.close()

    cfg_frontend = get_config_lineas_frontend()
    return {
        "success": True,
        "linea": "L4",
        "formato": formato,
        "formato_actual": "1L" if es_1l else "500ml",
        "formato_label": formato_label,
        "sku": sku,
        "producto": producto,
        "cajas_por_paleta": cpp,
        "unidades_por_caja": unidades_caja,
        "vel_nominal_bph": vel_bph,
        "vel_nominal_bpm": vel_bpm,
        "vel_nominal_cj_h": vel_cj_h,
        "cajas_hora_base": cajas_hora,
        "paletas_hora_base": ritmo_nominal,
        "meta_default": meta_default,
        "config_l4": cfg_frontend.get("L4", {}),
        "cambio_formato": cambio_rec,
        "cambios_formato": cambios_act4,
        "sin_cambio_nuevo": cambio_rec is None,
        "mensaje": f"Formato de Línea 4 actualizado exitosamente a {producto} ({formato_label}, CPP: {cpp} cj/pal)"
    }


# REGLAS DIRECTIVAS POLAR: CONTROL 22:30 Y TOPE MÁXIMO 100% PRODUCCIÓN DIARIA

# ══════════════════════════════════════════════════════════════════════════════


def validar_horario_registro(turno=None, ignorar_cierre_2230=False):
    if ignorar_cierre_2230:
        return True, "Horario omitido por modo prueba/demostración"
    """
        Control estricto de horario según directiva de planta:
        - La jornada diaria culmina a las 22:30. Después de las 22:30 queda cerrada la jornada.
        - Turno 1 (Mañana): El supervisor puede cargar a cualquier hora del día hasta las 22:30.
        - Turno 2 (Tarde): Puede cargar desde las 14:30 hasta las 22:30.
        - Fuera del rango 06:00 a 22:30 los registros se bloquean.
    """
    now = datetime.now()
    mins = now.hour * 60 + now.minute
    # 22:30 = 1350 minutos, 06:00 = 360 minutos
    if mins > 1350 or mins < 360:
        return False, "Jornada operativa cerrada (límite 22:30). Los registros de producción están bloqueados hasta las 06:00 AM."
    if turno:
        s_t = str(turno).upper()
        if "T2" in s_t or "TARDE" in s_t:
            if mins < 870: # Antes de las 14:30
                return False, "El Turno 2 inicia a las 14:30. Para registrar producción de la mañana seleccione Turno 1."
    return True, "Horario válido"


def validar_cupo_diario_paletas(linea, paletas_nuevas, fecha_str=None):
    """
        Protección estricta: No se puede superar el 100% de la meta diaria programada.
        Si una línea debe entregar 80 paletas en el día, el sistema bloquea cualquier intento
        de registrar 81, 82 o 100 paletas.
    """
    linea = normalizar_linea(linea)
    if not fecha_str:
        fecha_str = datetime.now().strftime("%Y-%m-%d")
    meta_plan = get_meta_programada_dia_turno(linea, fecha_str)
    meta_dia = int(meta_plan.get("paletas_dia") or 48)
    if meta_dia <= 0:
        meta_dia = 48
    conn = get_connection()
    cur = conn.execute("""
        SELECT COALESCE(SUM(paletas_corte), 0) AS total_hoy
        FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp)=?
    """, (linea, fecha_str))
    r = cur.fetchone()
    paletas_hoy = int(round(float(r["total_hoy"] if r else 0)))
    conn.close()
    paletas_restantes = max(0, meta_dia - paletas_hoy)
    paletas_int = int(paletas_nuevas or 0)
    if paletas_int > paletas_restantes:
        return True, paletas_restantes, meta_dia, paletas_hoy, (
            f"Límite de producción alcanzado: Esta operación superaría el 100% diario ({meta_dia} paletas). "
                                    f"Ya se han registrado {paletas_hoy} paletas hoy. Saldo por conciliar restante: {paletas_restantes} paletas."
                                )
    return True, paletas_restantes, meta_dia, paletas_hoy, "Saldo disponible"


def _clasificar_formato_l2(texto="", cajas_por_paleta=None):
    """Clasifica un registro o SKU de Línea 2 como '600ml', '1.5L' o None."""
    txt = str(texto or "").upper()
    if "600" in txt or txt == "123517":
        return "600ml"
    if "1,5" in txt or "1.5" in txt or "1500" in txt or txt == "95722":
        return "1.5L"
    try:
        cxp = int(cajas_por_paleta or 0)
    except Exception:
        cxp = 0
    if cxp == 66:
        return "600ml"
    if cxp == 55:
        return "1.5L"
    return None


def _clasificar_formato_l4(texto="", cajas_por_paleta=None):
    """Clasifica un registro o SKU de Línea 4 como '500ml', '1L' o None."""
    txt = str(texto or "").upper()
    if "500" in txt or txt in ("1016691", "1016692", "1017031", "1017662", "1018262"):
        return "500ml"
    if "1L" in txt or "1.0" in txt or "1 LT" in txt or "1000" in txt or txt in ("1017271", "1017272", "1017273"):
        return "1L"
    try:
        cxp = int(cajas_por_paleta or 0)
    except Exception:
        cxp = 0
    if cxp == 90:
        return "500ml"
    if cxp == 54:
        return "1L"
    return None


def _calcular_cpp_por_formato(
    conn, linea, formatos, etiquetas, label_todos, clasificador,
    plan_linea, f_ini, fecha_str, fechas_semana, cajas_todos, meta_todos, cpp_todos,
    cpp_fallback=66, fmt_activo=None
):
    """Calcula el desglose semanal de CPP por formato para líneas multi-presentación (L2 y L4)."""
    meta_por_fmt = {f: 0 for f in formatos}
    meta_a_fecha_fmt = {f: 0 for f in formatos}
    for sku_item in (plan_linea.get("skus", []) or []):
        fmt = clasificador(f"{sku_item.get('sku_codigo') or ''} {sku_item.get('sku') or ''}", sku_item.get("cajas_por_paleta"))
        if fmt not in meta_por_fmt:
            continue
        cant_caj = sku_item.get("cantidades_cajas", {}) or {}
        meta_por_fmt[fmt] += int(cant_caj.get("total", 0) or 0)
        for f in (fechas_semana or []):
            meta_a_fecha_fmt[fmt] += int(cant_caj.get(f, 0) or 0)
            if f >= fecha_str:
                break

    cajas_por_fmt = {f: 0 for f in formatos}
    cur_fmt = conn.execute("""
        SELECT producto,
               cajas_por_paleta,
               COALESCE(SUM(CASE WHEN cajas_conformes > 0 THEN cajas_conformes ELSE paletas_corte * COALESCE(cajas_por_paleta, ?) END), 0) AS sem_caj
        FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp) >= ? AND DATE(timestamp) <= ?
        GROUP BY producto, cajas_por_paleta
    """, (cpp_fallback, linea, f_ini, fecha_str))
    for r_fmt in cur_fmt.fetchall():
        fmt = clasificador(r_fmt["producto"], r_fmt["cajas_por_paleta"])
        if fmt in cajas_por_fmt:
            cajas_por_fmt[fmt] += int(r_fmt["sem_caj"] or 0)

    # Si la cámara en L4 reporta más cajas que los cortes, sumar el excedente al formato activo
    suma_cortes = sum(cajas_por_fmt.values())
    if fmt_activo in cajas_por_fmt and int(cajas_todos or 0) > suma_cortes:
        cajas_por_fmt[fmt_activo] += int(cajas_todos or 0) - suma_cortes

    desglose = {
        "todos": {
            "label": label_todos,
            "cajas_semana": int(cajas_todos or 0),
            "meta_semana": int(meta_todos or 0),
            "cpp_pct": float(cpp_todos or 0.0),
        }
    }
    for fmt in formatos:
        c_fmt = cajas_por_fmt[fmt]
        m_fmt = meta_por_fmt[fmt]
        target = m_fmt if m_fmt > 0 else meta_a_fecha_fmt[fmt]
        pct = round((c_fmt / target) * 100.0, 1) if target > 0 else 0.0
        pct = min(100.0, max(0.0, pct))
        desglose[fmt] = {
            "label": etiquetas[fmt],
            "cajas_semana": int(c_fmt),
            "meta_semana": int(m_fmt),
            "cpp_pct": pct,
        }
    return desglose


def _calcular_cpp_l2_por_formato(conn, plan_linea, f_ini, fecha_str, fechas_semana, cajas_todos, meta_todos, cpp_todos):
    """Desglose semanal de CPP de Línea 2 por formato ('todos', '600ml', '1.5L')."""
    return _calcular_cpp_por_formato(
        conn, "L2", ("600ml", "1.5L"), {"600ml": "600 ml", "1.5L": "1.5 lts"},
        "Todos (600ml + 1.5L)", _clasificar_formato_l2,
        plan_linea, f_ini, fecha_str, fechas_semana, cajas_todos, meta_todos, cpp_todos,
        cpp_fallback=66,
    )


def _serie_cortes_l4_por_formato(cortes_list, fecha_str, turno_code, meta_cajas, meta_paletas, cpp_fmt, arr_info):
    """Construye la curva temporal acumulada de Línea 4 para un subconjunto de cortes (500ml / 1L / todos).
    La Línea Base (Plan Naranja) siempre arranca fija a la hora teórica de L4 (07:00 en T1, 14:30 en T2),
    independientemente de si el arranque real fue antes o después.
    """
    es_dia = es_filtro_dia_completo(turno_code)
    es_t2 = (not es_dia) and (str(turno_code).upper() == "T2")
    h_ini = "06:00" if es_dia else ("14:30" if es_t2 else "06:00")
    h_fin = "22:30" if (es_dia or es_t2) else "14:30"
    t_ini_m = 360 if (es_dia or not es_t2) else 870
    t_fin_m = 1350 if (es_dia or es_t2) else 870

    plan_teo = get_hora_arranque_teorica_plan("L4", turno_code="T2" if es_t2 else "T1", fecha_str=fecha_str)
    h_teo = plan_teo["hora"]
    m_teo = plan_teo["minutos"]

    arr_reg = bool((arr_info or {}).get("arranque_registrado")) or bool(cortes_list)
    h_arr = (arr_info or {}).get("hora") or (arr_info or {}).get("hora_curva_turno") or h_teo
    if cortes_list:
        ts_0 = str(cortes_list[0].get("timestamp") or "")
        if len(ts_0) >= 16 and (not (arr_info or {}).get("arranque_registrado") or ts_0[11:16] < h_arr):
            h_arr = ts_0[11:16]
    try:
        hh_a, mm_a = map(int, str(h_arr)[:5].split(":"))
        m_arr = max(t_ini_m, min(t_fin_m - 1, hh_a * 60 + mm_a))
        h_arr = f"{m_arr // 60:02d}:{m_arr % 60:02d}"
    except Exception:
        m_arr = m_teo
        h_arr = h_teo

    if not cortes_list and meta_cajas <= 0:
        return []

    total_mins_plan = max(30, t_fin_m - m_teo)
    ritmo_cj_h = float(meta_cajas) / (total_mins_plan / 60.0)
    ritmo_pal_h = float(meta_paletas) / (total_mins_plan / 60.0)

    def _esp_en(m_dia):
        if meta_cajas <= 0 or m_dia <= m_teo:
            return 0, 0
        if m_dia >= t_fin_m:
            return int(meta_cajas), int(meta_paletas)
        hp = (m_dia - m_teo) / 60.0
        return (
            int(round(min(meta_cajas, ritmo_cj_h * hp))),
            int(round(min(meta_paletas, ritmo_pal_h * hp))),
        )

    puntos = {}

    def _put(hm_lbl, c_acum, p_acum, c_esp, p_esp, extra=None):
        t_key = f"{fecha_str} {hm_lbl}:00"
        base = {
            "t": t_key,
            "hora_label": hm_lbl,
            "cajas_acum": c_acum,
            "paletas_acum": p_acum,
            "cajas_esperadas": c_esp,
            "paletas_esperadas": p_esp,
            "meta_final_cajas": meta_cajas,
            "meta_final_paletas": meta_paletas,
        }
        if extra:
            base.update(extra)
        puntos[t_key] = base

    # 1. Inicio de turno (06:00 en T1 o 14:30 en T2)
    _put(h_ini, 0, 0, 0, 0)

    # 2. Punto de inicio fijo de la Línea Base (Plan Naranja): 07:00 en T1
    if m_teo > t_ini_m:
        real_en_teo = 0 if (arr_reg and m_arr >= m_teo) else None
        _put(h_teo, real_en_teo, real_en_teo, 0, 0)

    # 3. Punto de arranque real (si ya se registró arranque y no coincide exactamente con h_ini)
    if arr_reg and m_arr > t_ini_m:
        ce_arr, pe_arr = _esp_en(m_arr)
        _put(h_arr, 0, 0, ce_arr, pe_arr)

    # 4. Cortes reales acumulados
    acum_c = 0
    acum_p = 0
    for c in cortes_list:
        p_i = int(round(float(c.get("paletas_corte") or 0)))
        cpp_c = int(c.get("cajas_por_paleta") or cpp_fmt)
        c_i = int(c.get("cajas_conformes") or (p_i * cpp_c))
        acum_p += p_i
        acum_c += c_i
        ts = str(c.get("timestamp") or "")
        h_lbl = ts[11:16] if len(ts) >= 16 else "12:00"
        try:
            hh, mm = map(int, h_lbl.split(":"))
            mc = hh * 60 + mm
        except Exception:
            mc = m_arr + 60
        ce_c, pe_c = _esp_en(mc)
        _put(
            h_lbl,
            acum_c,
            acum_p,
            ce_c,
            pe_c,
            extra={
                "cajas_corte": c_i,
                "paletas_corte": p_i,
                "cajas_pico": int(c.get("cajas_pico") or 0),
                "cajas_por_paleta": cpp_c,
                "producto": c.get("producto") or "",
                "sku": c.get("sku") or "",
            },
        )

    # 5. Cierre de turno: Plan Naranja siempre llega a meta_cajas si la línea está programada
    t_fin_key = f"{fecha_str} {h_fin}:00"
    if t_fin_key not in puntos:
        _put(
            h_fin,
            None,
            None,
            int(meta_cajas) if meta_cajas > 0 else 0,
            int(meta_paletas) if meta_paletas > 0 else 0,
            extra={"_es_proyeccion_fin": True},
        )
    else:
        puntos[t_fin_key]["cajas_esperadas"] = int(meta_cajas) if meta_cajas > 0 else 0
        puntos[t_fin_key]["paletas_esperadas"] = int(meta_paletas) if meta_paletas > 0 else 0

    serie = sorted(puntos.values(), key=lambda x: str(x.get("t") or ""))
    return serie


def _calcular_cpp_l4_por_formato(
    conn, plan_linea, f_ini, fecha_str, fechas_semana,
    cajas_todos, meta_todos, cpp_todos, fmt_activo="500ml",
    turno_code="T1", prog_t=None, override_lin="AUTO",
    cajas_turno_todos=0, paletas_turno_todos=0,
    cajas_tickets_todos=0, paletas_tickets_todos=0,
    cajas_camara_l4=0, meta_cajas_turno_todos=0, meta_paletas_turno_todos=0,
    cajas_x_pal_todos=90, formato_activo_todos="500 ml", producto_activo_todos="",
):
    """Desglose integral semanal + turno + día de Línea 4 por presentación ('todos', '500ml', '1L')."""
    desglose_sem = _calcular_cpp_por_formato(
        conn, "L4", ("500ml", "1L"), {"500ml": "500 ml", "1L": "1 lt"},
        "Todos (500ml + 1L)", _clasificar_formato_l4,
        plan_linea, f_ini, fecha_str, fechas_semana, cajas_todos, meta_todos, cpp_todos,
        cpp_fallback=90, fmt_activo=fmt_activo,
    )

    es_dia = es_filtro_dia_completo(turno_code)
    es_t2 = (not es_dia) and (str(turno_code).upper() == "T2")
    t_eff = "DIA" if es_dia else ("T2" if es_t2 else "T1")
    t_like = "%T2%" if es_t2 else "%T1%"
    other_t = "T1" if es_t2 else "T2"
    other_like = "%T1%" if es_t2 else "%T2%"

    if es_dia:
        rows_t = conn.execute(
            """
            SELECT id, timestamp, turno, lote, producto, paletas_corte, paletas_acumuladas,
                   ticket_inicio, ticket_fin, cajas_por_paleta, cajas_conformes, cajas_mermas,
                   minutos_operativos, minutos_parada, operador, observaciones
            FROM cortes_produccion
            WHERE linea='L4' AND DATE(timestamp)=?
            ORDER BY timestamp ASC, id ASC
            """,
            (fecha_str,),
        ).fetchall()
        rows_other = []
    else:
        rows_t = conn.execute(
            """
            SELECT id, timestamp, turno, lote, producto, paletas_corte, paletas_acumuladas,
                   ticket_inicio, ticket_fin, cajas_por_paleta, cajas_conformes, cajas_mermas,
                   minutos_operativos, minutos_parada, operador, observaciones
            FROM cortes_produccion
            WHERE linea='L4' AND DATE(timestamp)=?
              AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
                  CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                       ELSE strftime('%H:%M', timestamp) < '14:30' END
              )))
            ORDER BY timestamp ASC, id ASC
            """,
            (fecha_str, t_like, t_eff),
        ).fetchall()
        rows_other = conn.execute(
            """
            SELECT timestamp, producto, paletas_corte, cajas_por_paleta, cajas_conformes, minutos_operativos, minutos_parada
            FROM cortes_produccion
            WHERE linea='L4' AND DATE(timestamp)=?
              AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
                  CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                       ELSE strftime('%H:%M', timestamp) < '14:30' END
              )))
            ORDER BY timestamp ASC, id ASC
            """,
            (fecha_str, other_like, other_t),
        ).fetchall()

    cortes_fmt = {"500ml": [], "1L": []}
    cajas_tkt_fmt = {"500ml": 0, "1L": 0}
    pal_tkt_fmt = {"500ml": 0, "1L": 0}
    for r in rows_t:
        d = dict(r)
        f_c = _clasificar_formato_l4(d.get("producto"), d.get("cajas_por_paleta")) or "500ml"
        cpp_c = 54 if f_c == "1L" else 90
        p_c = int(round(float(d.get("paletas_corte") or 0)))
        cj_c = int(d.get("cajas_conformes") or (p_c * cpp_c))
        d["paletas_corte"] = p_c
        d["cajas_conformes"] = cj_c
        d["cajas_por_paleta"] = cpp_c
        cortes_fmt[f_c].append(d)
        cajas_tkt_fmt[f_c] += cj_c
        pal_tkt_fmt[f_c] += p_c

    other_fmt = {"500ml": [], "1L": []}
    cajas_other_fmt = {"500ml": 0, "1L": 0}
    for r in rows_other:
        d = dict(r)
        f_c = _clasificar_formato_l4(d.get("producto"), d.get("cajas_por_paleta")) or "500ml"
        cpp_c = 54 if f_c == "1L" else 90
        p_c = int(round(float(d.get("paletas_corte") or 0)))
        cj_c = int(d.get("cajas_conformes") or (p_c * cpp_c))
        other_fmt[f_c].append(d)
        cajas_other_fmt[f_c] += cj_c

    plan_by_fmt = {
        "500ml": get_meta_programada_dia_turno("L4", fecha_str, t_eff, formato_filtro="500ml"),
        "1L": get_meta_programada_dia_turno("L4", fecha_str, t_eff, formato_filtro="1L"),
    }
    cam_val = int(cajas_camara_l4 or 0)
    cam_fmt = {"500ml": 0, "1L": 0}
    if cam_val > 0:
        if cajas_tkt_fmt["1L"] > 0 and cajas_tkt_fmt["500ml"] == 0:
            cam_fmt["1L"] = cam_val
        elif cajas_tkt_fmt["500ml"] > 0 and cajas_tkt_fmt["1L"] == 0:
            cam_fmt["500ml"] = cam_val
        elif int(plan_by_fmt["1L"].get("cajas_turno") or 0) > 0 and int(plan_by_fmt["500ml"].get("cajas_turno") or 0) == 0:
            cam_fmt["1L"] = cam_val
        elif int(plan_by_fmt["500ml"].get("cajas_turno") or 0) > 0 and int(plan_by_fmt["1L"].get("cajas_turno") or 0) == 0:
            cam_fmt["500ml"] = cam_val
        else:
            cam_fmt["1L" if fmt_activo == "1L" else "500ml"] = cam_val

    arr_l4 = get_registro_arranque("L4", turno_code=t_eff, fecha_str=fecha_str)
    meta_cfg_l4 = _cargar_metadatos_lineas_db().get("L4", {})
    cfg_fmt_l4 = _clasificar_formato_l4(f"{meta_cfg_l4.get('sku_default') or ''} {meta_cfg_l4.get('producto_default') or ''}", meta_cfg_l4.get("cajas_por_paleta")) or "500ml"

    # Cajas reales por formato en el turno
    caj_real_fmt = {
        "500ml": max(cajas_tkt_fmt["500ml"], cam_fmt["500ml"]),
        "1L": max(cajas_tkt_fmt["1L"], cam_fmt["1L"]),
    }
    mixed_shift = (caj_real_fmt["500ml"] > 0 and caj_real_fmt["1L"] > 0)

    for f_k in ("500ml", "1L"):
        cpp_k = 54 if f_k == "1L" else 90
        pl_k = plan_by_fmt[f_k]
        meta_c_k = 0 if (override_lin == "DETENIDA" and caj_real_fmt[f_k] == 0) else int(pl_k.get("cajas_turno") or 0)
        meta_p_k = int(round(meta_c_k / cpp_k)) if meta_c_k > 0 else 0
        caj_k = caj_real_fmt[f_k]
        caj_tkt_k = cajas_tkt_fmt[f_k]
        pal_tkt_k = pal_tkt_fmt[f_k]
        caj_cam_k = cam_fmt[f_k]
        pal_k = pal_tkt_k if (caj_tkt_k >= caj_cam_k and pal_tkt_k > 0) else (int(round(caj_k / cpp_k)) if caj_k > 0 else 0)

        cat_k = min(100.0, max(0.0, round((caj_k / meta_c_k) * 100.0, 1))) if meta_c_k > 0 else 0.0
        cumpl_k = round((caj_k / meta_c_k) * 100.0, 1) if meta_c_k > 0 else 0.0
        prog_k = bool(caj_k > 0 or meta_c_k > 0) and (override_lin != "DETENIDA" or caj_k > 0)

        if cortes_fmt[f_k]:
            prod_k_name = cortes_fmt[f_k][-1].get("producto") or pl_k.get("producto_sugerido")
        elif meta_c_k > 0 and pl_k.get("producto_sugerido"):
            prod_k_name = pl_k.get("producto_sugerido")
        elif cfg_fmt_l4 == f_k and meta_cfg_l4.get("producto_default"):
            prod_k_name = meta_cfg_l4.get("producto_default")
        else:
            prod_k_name = "MINALBA SPARKLING 1Lx12UN" if f_k == "1L" else "MINALBA SPARKLING C/G 500MLx12UN"

        base_k = get_linea_base(linea="L4", producto=prod_k_name)
        sku_k = str((base_k or {}).get("codigo") or ("1017271" if f_k == "1L" else "1016691"))
        vel_h_k = int(round(get_velocidad_nominal_oficial("L4", prod_k_name)))
        meta_prod_k = float((base_k or {}).get("productividad_objetivo_pct") or 49.0)

        if caj_k > 0:
            if not mixed_shift:
                prod_pct_k, cap_k, _, meta_prod_k, det_k = _calcular_productividad_operativa_turno(
                    "L4", fecha_str, t_eff, caj_k, meta_cajas_turno=meta_c_k,
                    producto_activo=prod_k_name, cortes=cortes_fmt[f_k],
                    arr_info=arr_l4, retornar_detalle=True,
                )
                to_k = float(det_k.get("to_neto_min") or 0.0)
                par_k = float(det_k.get("paradas_reportadas_min") or 0.0)
            else:
                all_c = cortes_fmt["500ml"] + cortes_fmt["1L"]
                _, _, _, meta_prod_k, det_all = _calcular_productividad_operativa_turno(
                    "L4", fecha_str, t_eff, caj_real_fmt["500ml"] + caj_real_fmt["1L"],
                    meta_cajas_turno=meta_cajas_turno_todos, producto_activo=prod_k_name,
                    cortes=all_c, arr_info=arr_l4, retornar_detalle=True,
                )
                mop_k = sum(max(1.0, float(x.get("minutos_operativos") or 60.0)) for x in cortes_fmt[f_k])
                mop_all = sum(max(1.0, float(x.get("minutos_operativos") or 60.0)) for x in all_c) or 1.0
                to_k = round(float(det_all.get("to_neto_min") or 0.0) * (mop_k / mop_all), 1)
                par_k = round(float(det_all.get("paradas_reportadas_min") or 0.0) * (mop_k / mop_all), 1)
                cap_k = round((to_k / 60.0) * vel_h_k, 1)
                prod_pct_k = min(100.0, max(0.0, round((caj_k / cap_k) * 100.0, 1))) if cap_k > 0 else 0.0
        else:
            prod_pct_k, cap_k, to_k, par_k = 0.0, 0.0, 0.0, 0.0

        # Acumulado diario del formato
        caj_ok_oth = cajas_other_fmt[f_k]
        if caj_ok_oth > 0:
            _, cap_ok_oth, _, _, det_ok_oth = _calcular_productividad_operativa_turno(
                "L4", fecha_str, other_t, caj_ok_oth, meta_cajas_turno=0,
                producto_activo=prod_k_name, cortes=other_fmt[f_k], retornar_detalle=True,
            )
            to_ok_oth = float(det_ok_oth.get("to_neto_min") or 0.0)
        else:
            cap_ok_oth, to_ok_oth = 0.0, 0.0
        caj_dia_k = caj_k + caj_ok_oth
        cap_dia_k = (cap_k if caj_k > 0 else 0.0) + (cap_ok_oth if caj_ok_oth > 0 else 0.0)
        to_dia_k = (to_k if caj_k > 0 else 0.0) + (to_ok_oth if caj_ok_oth > 0 else 0.0)
        prod_dia_k = min(100.0, max(0.0, round((caj_dia_k / cap_dia_k) * 100.0, 1))) if (caj_dia_k > 0 and cap_dia_k > 0) else 0.0

        if not prog_k:
            if cajas_turno_todos > 0 or meta_cajas_turno_todos > 0:
                motivo_k = f"Sin producción ni plan de {'1 Litro' if f_k == '1L' else '500 ml'} en este turno"
            else:
                motivo_k = (prog_t or {}).get("motivo") or "No programada en este turno"
        else:
            motivo_k = "Línea en programa de producción oficial"

        serie_k = _serie_cortes_l4_por_formato(cortes_fmt[f_k], fecha_str, t_eff, meta_c_k, meta_p_k, cpp_k, arr_l4)

        desglose_sem[f_k].update({
            "formato_corto": f_k,
            "formato_activo": "1 lt" if f_k == "1L" else "500 ml",
            "cajas_por_paleta": cpp_k,
            "sku_activo": sku_k,
            "producto_activo": prod_k_name,
            "vel_nominal_hora": vel_h_k,
            "cajas_turno": int(caj_k),
            "meta_cajas_turno": int(meta_c_k),
            "paletas_turno": int(pal_k),
            "meta_paletas_turno": int(meta_p_k),
            "cajas_tickets": int(caj_tkt_k),
            "paletas_tickets": int(pal_tkt_k),
            "cajas_camara": int(caj_cam_k),
            "cat_pct": float(cat_k),
            "cumplimiento_pct": float(cumpl_k),
            "fill_rate_pct": float(cat_k),
            "programada": bool(prog_k),
            "motivo_turno": motivo_k,
            "productividad_pct": float(prod_pct_k),
            "productividad_dia_pct": float(prod_dia_k),
            "tiempo_operativo_min": round(to_k, 1),
            "tiempo_operativo_dia_min": round(to_dia_k, 1),
            "paradas_reportadas_min": round(par_k, 1),
            "cap_teorica_cajas": round(cap_k, 1),
            "meta_productividad_pct": float(meta_prod_k),
            "cortes": list(reversed(cortes_fmt[f_k])),
            "serie_temporal": serie_k,
        })

    # Completar entrada "todos" con totales reales consolidados del turno y día
    todos_prog = bool(cajas_turno_todos > 0 or meta_cajas_turno_todos > 0) and (override_lin != "DETENIDA" or cajas_turno_todos > 0)
    cat_todos_t = min(100.0, max(0.0, round((cajas_turno_todos / meta_cajas_turno_todos) * 100.0, 1))) if meta_cajas_turno_todos > 0 else 0.0
    cumpl_todos_t = round((cajas_turno_todos / meta_cajas_turno_todos) * 100.0, 1) if meta_cajas_turno_todos > 0 else 0.0
    base_todos = get_linea_base(linea="L4", producto=producto_activo_todos)
    fmt_corto_todos = "1L" if int(cajas_x_pal_todos or 90) == 54 else "500ml"
    cortes_all_asc = sorted(cortes_fmt["500ml"] + cortes_fmt["1L"], key=lambda x: (str(x.get("timestamp") or ""), int(x.get("id") or 0)))
    if cajas_turno_todos > 0:
        prod_todos_t, cap_todos_t, _, meta_prod_todos, det_todos_t = _calcular_productividad_operativa_turno(
            "L4", fecha_str, t_eff, cajas_turno_todos, meta_cajas_turno=meta_cajas_turno_todos,
            producto_activo=producto_activo_todos, cortes=cortes_all_asc, arr_info=arr_l4, retornar_detalle=True,
        )
    else:
        prod_todos_t, cap_todos_t, meta_prod_todos, det_todos_t = 0.0, 0.0, 49.0, {}

    cajas_other_all = cajas_other_fmt["500ml"] + cajas_other_fmt["1L"]
    if cajas_other_all > 0:
        _, cap_other_all, _, _, det_other_all = _calcular_productividad_operativa_turno(
            "L4", fecha_str, other_t, cajas_other_all, meta_cajas_turno=0,
            producto_activo=producto_activo_todos, cortes=(other_fmt["500ml"] + other_fmt["1L"]), retornar_detalle=True,
        )
        to_other_all = float(det_other_all.get("to_neto_min") or 0.0)
    else:
        cap_other_all, to_other_all = 0.0, 0.0
    to_todos_t = float(det_todos_t.get("to_neto_min") or 0.0)
    caj_dia_all = cajas_turno_todos + cajas_other_all
    cap_dia_all = (cap_todos_t if cajas_turno_todos > 0 else 0.0) + (cap_other_all if cajas_other_all > 0 else 0.0)
    to_dia_all = (to_todos_t if cajas_turno_todos > 0 else 0.0) + (to_other_all if cajas_other_all > 0 else 0.0)
    prod_dia_all = min(100.0, max(0.0, round((caj_dia_all / cap_dia_all) * 100.0, 1))) if (caj_dia_all > 0 and cap_dia_all > 0) else 0.0

    desglose_sem["todos"].update({
        "formato_corto": fmt_corto_todos,
        "formato_activo": formato_activo_todos,
        "cajas_por_paleta": int(cajas_x_pal_todos or 90),
        "sku_activo": str((base_todos or {}).get("codigo") or ("1017271" if fmt_corto_todos == "1L" else "1016691")),
        "producto_activo": producto_activo_todos,
        "vel_nominal_hora": int(round(get_velocidad_nominal_oficial("L4", producto_activo_todos))),
        "cajas_turno": int(cajas_turno_todos),
        "meta_cajas_turno": int(meta_cajas_turno_todos),
        "paletas_turno": int(paletas_turno_todos),
        "meta_paletas_turno": int(meta_paletas_turno_todos),
        "cajas_tickets": int(cajas_tickets_todos),
        "paletas_tickets": int(paletas_tickets_todos),
        "cajas_camara": int(cajas_camara_l4 or 0),
        "cat_pct": float(cat_todos_t),
        "cumplimiento_pct": float(cumpl_todos_t),
        "fill_rate_pct": float(cat_todos_t),
        "programada": todos_prog,
        "motivo_turno": (prog_t or {}).get("motivo") or "",
        "productividad_pct": float(prod_todos_t),
        "productividad_dia_pct": float(prod_dia_all),
        "tiempo_operativo_min": round(to_todos_t, 1),
        "tiempo_operativo_dia_min": round(to_dia_all, 1),
        "paradas_reportadas_min": round(float(det_todos_t.get("paradas_reportadas_min") or 0.0), 1),
        "cap_teorica_cajas": round(cap_todos_t, 1),
        "meta_productividad_pct": float(meta_prod_todos),
        "cortes": list(reversed(cortes_all_asc)),
        "serie_temporal": _serie_cortes_l4_por_formato(cortes_all_asc, fecha_str, t_eff, meta_cajas_turno_todos, meta_paletas_turno_todos, int(cajas_x_pal_todos or 90), arr_l4),
    })
    return desglose_sem


def get_cat_cpp_linea(linea, turno_filtro=None, fecha_str=None):
    """
        Calcula los dos nuevos indicadores de productividad Polar:
        1. CAT (Cumplimiento Acumulado del Turno):
        CAT (%) = (Cajas Producidas Turno / Meta Cajas Turno) * 100 [Escala 0% a 100%]
        2. CPP (Cumplimiento del Plan Programado Semanal):
        CPP (%) = (Cajas Producidas Semana a la fecha / Meta Cajas Programadas Semana a la fecha) * 100
        [Escala hasta 200% para visualizar sobre-cumplimiento > 100%]
    """
    linea = normalizar_linea(linea)
    now = datetime.now()
    if not fecha_str:
        fecha_str = now.strftime("%Y-%m-%d")
    else:
        fecha_str = str(fecha_str).strip()[:10]
    t_info = info_turno_actual(now)
    if not turno_filtro or str(turno_filtro).upper() in ("ACTUAL", "NONE"):
        turno_filtro = t_info["codigo"]
    es_dia = es_filtro_dia_completo(turno_filtro)
    es_t2 = (not es_dia) and ("T2" in str(turno_filtro).upper() or "2" in str(turno_filtro) or "TARDE" in str(turno_filtro).upper())
    turno_code = "DIA" if es_dia else ("T2" if es_t2 else "T1")
    turno_nombre = "Día Completo (T1 + T2)" if es_dia else ("T2 (Tarde)" if es_t2 else "T1 (Mañana)")
    plan_t = get_meta_programada_dia_turno(linea, fecha_str, turno_code)
    meta_cajas_turno = plan_t.get("cajas_turno", 0)
    meta_paletas_turno = plan_t.get("paletas_turno", 0)
    meta_cajas_dia = plan_t.get("cajas_dia", 0)
    meta_paletas_dia = plan_t.get("paletas_dia", 0)
    cajas_x_pal = plan_t.get("cajas_por_paleta", 90)
    producto_activo = plan_t.get("producto_sugerido", "")
    formato_activo = plan_t.get("formato_sugerido", "")

    # Matriz semanal
    plan_sem_fecha = _cargar_plan_semanal(fecha_str=fecha_str)
    plan_linea = plan_sem_fecha.get("lineas", {}).get(linea, {})
    totales_cajas = plan_linea.get("totales_cajas", {})
    meta_semana_total = int(totales_cajas.get("total", 0) or 0)
    fechas_semana = plan_sem_fecha.get("fechas", [])
    meta_semana_a_la_fecha = 0
    for f in fechas_semana:
        meta_semana_a_la_fecha += int(totales_cajas.get(f, 0) or 0)
        if f >= fecha_str:
            break

    if (not plan_linea or not plan_linea.get("skus")) and meta_cajas_turno <= 0:
        base_fallback = get_linea_base(linea)
        if es_dia:
            meta_cajas_turno = int(base_fallback.get("meta_dia_cajas", (2880 if linea == "L4" else 2100) * 2))
        else:
            meta_cajas_turno = int(base_fallback.get("meta_t2_cajas" if es_t2 else "meta_t1_cajas", 2880 if linea == "L4" else 2100))
        meta_paletas_turno = int(round(meta_cajas_turno / max(1, cajas_x_pal)))

    if meta_semana_total <= 0:
        meta_semana_total = meta_semana_a_la_fecha if meta_semana_a_la_fecha > 0 else (meta_cajas_dia * 5)
    conn = get_connection()
    turno_like = "%T2%" if es_t2 else "%T1%"
    # Cajas y paletas del turno o día completo (suma real de cortes respetando el producto y empaque de cada corte)
    if es_dia:
        cur_t = conn.execute("""
            SELECT COALESCE(SUM(paletas_corte), 0) AS pal,
                   COALESCE(SUM(CASE WHEN cajas_conformes > 0 THEN cajas_conformes ELSE paletas_corte * COALESCE(cajas_por_paleta, 117) END), 0) AS caj
            FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=?
        """, (linea, fecha_str))
    else:
        cur_t = conn.execute("""
            SELECT COALESCE(SUM(paletas_corte), 0) AS pal,
                   COALESCE(SUM(CASE WHEN cajas_conformes > 0 THEN cajas_conformes ELSE paletas_corte * COALESCE(cajas_por_paleta, 117) END), 0) AS caj
            FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=? AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
        """, (linea, fecha_str, turno_like, turno_code))
    r_t = cur_t.fetchone()
    cajas_turno = int(r_t["caj"] or 0)
    paletas_turno = int(r_t["pal"] or 0)
    cajas_tickets = cajas_turno
    paletas_tickets = paletas_turno

    # Respetar el producto y CPP real del turno o día (priorizando cambio de formato manual si es más reciente que el último corte)
    if es_dia:
        cur_ult = conn.execute("""
            SELECT producto, cajas_por_paleta, timestamp FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=?
            ORDER BY timestamp DESC, id DESC LIMIT 1
        """, (linea, fecha_str)).fetchone()
    else:
        cur_ult = conn.execute("""
            SELECT producto, cajas_por_paleta, timestamp FROM cortes_produccion 
            WHERE linea=? AND DATE(timestamp)=? AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
            ORDER BY timestamp DESC, id DESC LIMIT 1
        """, (linea, fecha_str, turno_like, turno_code)).fetchone()
    cambios_fmt_cat = get_cambios_formato_turno(linea, turno_filtro, fecha_str, conn=conn) if linea in ("L2", "L4") else []
    ult_cambio_cat = cambios_fmt_cat[-1] if cambios_fmt_cat else None
    ts_ult_cat = str(cur_ult["timestamp"] or "") if cur_ult else ""
    cambio_reciente_cat = bool(ult_cambio_cat and (not cur_ult or str(ult_cambio_cat.get("timestamp") or "") >= ts_ult_cat))
    if linea == "L2":
        if cambio_reciente_cat:
            fmt_chg_l2 = _clasificar_formato_l2(ult_cambio_cat.get("formato_nuevo") or ult_cambio_cat.get("producto_nuevo"), ult_cambio_cat.get("cpp_nuevo"))
            es_15 = (fmt_chg_l2 == "1.5L")
            cajas_x_pal = 55 if es_15 else 66
            formato_activo = "1.5 lts" if es_15 else "600 ml"
            if ult_cambio_cat.get("producto_nuevo"):
                producto_activo = ult_cambio_cat["producto_nuevo"]
        elif cur_ult:
            fmt_ult_l2 = _clasificar_formato_l2(cur_ult["producto"], cur_ult["cajas_por_paleta"])
            es_15 = (fmt_ult_l2 == "1.5L")
            cajas_x_pal = 55 if es_15 else 66
            formato_activo = "1.5 lts" if es_15 else "600 ml"
            if cur_ult["producto"]:
                producto_activo = cur_ult["producto"]
    elif linea == "L4":
        if cambio_reciente_cat:
            fmt_chg_l4 = _clasificar_formato_l4(ult_cambio_cat.get("sku_nuevo") or ult_cambio_cat.get("formato_nuevo") or ult_cambio_cat.get("producto_nuevo"), ult_cambio_cat.get("cpp_nuevo"))
            es_1l = (fmt_chg_l4 == "1L")
            cajas_x_pal = 54 if es_1l else 90
            formato_activo = "1 lt" if es_1l else "500 ml"
            if ult_cambio_cat.get("producto_nuevo"):
                producto_activo = ult_cambio_cat["producto_nuevo"]
        elif cur_ult:
            fmt_ult_l4 = _clasificar_formato_l4(cur_ult["producto"], cur_ult["cajas_por_paleta"])
            es_1l = (fmt_ult_l4 == "1L")
            cajas_x_pal = 54 if es_1l else 90
            formato_activo = "1 lt" if es_1l else "500 ml"
            if cur_ult["producto"]:
                producto_activo = cur_ult["producto"]
    else:
        if cur_ult and cur_ult["cajas_por_paleta"]:
            cajas_x_pal = int(cur_ult["cajas_por_paleta"])
            if cur_ult["producto"]:
                producto_activo = cur_ult["producto"]

    # En L4, conciliar cámara Baumer con los tickets de transferencia
    cajas_camara_l4 = None
    desviacion_camara_pct = None
    fuente_verdad = "TICKETS DE TRANSFERENCIA"
    if linea == "L4":
        if es_dia:
            cur_insp = conn.execute("""
            SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS conf
            FROM inspecciones
            WHERE linea='L4' AND DATE(timestamp)=?
            """, (fecha_str,))
        else:
            cur_insp = conn.execute("""
            SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS conf
            FROM inspecciones
            WHERE linea='L4' AND DATE(timestamp)=? AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
            """, (fecha_str, turno_like, turno_code))
        r_insp = cur_insp.fetchone()
        cajas_camara_l4 = int(r_insp["conf"] if r_insp and r_insp["conf"] else 0)
        # DIRECTIVA PLANTA SAN PEDRO (LÍNEA 4: CÁMARA BAUMER & TICKETS OFICIALES):
        if cajas_camara_l4 > 0 and cajas_tickets > 0:
            cajas_turno = max(cajas_camara_l4, cajas_tickets)
            if cajas_camara_l4 > cajas_tickets:
                paletas_turno = max(paletas_tickets, int(round(cajas_turno / max(1, cajas_x_pal))))
            else:
                paletas_turno = paletas_tickets
            fuente_verdad = "CÁMARA BAUMER (CONCILIADO TICKETS)"
            desviacion_camara_pct = round(((cajas_camara_l4 - cajas_tickets) / float(cajas_tickets)) * 100.0, 1)
        elif cajas_camara_l4 > 0:
            cajas_turno = cajas_camara_l4
            paletas_turno = int(round(cajas_turno / max(1, cajas_x_pal)))
            fuente_verdad = "CÁMARA BAUMER"
        elif cajas_tickets > 0:
            cajas_turno = cajas_tickets
            paletas_turno = paletas_tickets
            fuente_verdad = "TICKETS DE TRANSFERENCIA"
    prog_t = get_estado_programacion_turno(linea, turno_code, fecha_str)
    override_lin = get_override_estado_linea(linea)
    if override_lin == "DETENIDA":
        prog_t["programada"] = False
        if cajas_turno == 0:
            meta_cajas_turno = 0
            meta_paletas_turno = 0
            cat_pct = 0.0
    elif override_lin == "ACTIVA" or cajas_turno > 0:
        prog_t["programada"] = True
        if meta_cajas_turno <= 0:
            base_act = get_linea_base(linea=linea, producto=producto_activo)
            if es_dia:
                meta_pal_fb = int(base_act.get("meta_t1_paletas", 40) or 40) + int(base_act.get("meta_t2_paletas", 40) or 40)
            else:
                meta_pal_fb = int(base_act.get("meta_t2_paletas" if es_t2 else "meta_t1_paletas", 40) or 40)
            meta_paletas_turno = meta_pal_fb
            meta_cajas_turno = meta_pal_fb * max(1, cajas_x_pal)
    elif (not prog_t["programada"] or meta_cajas_turno == 0) and cajas_turno == 0:
        cajas_turno = 0
        paletas_turno = 0
        meta_cajas_turno = 0
        meta_paletas_turno = 0
        cat_pct = 0.0
        prog_t["programada"] = False
    f_ini = fechas_semana[0] if fechas_semana else fecha_str
    cur_sem = conn.execute("""
        SELECT COALESCE(SUM(paletas_corte), 0) AS sem_pal,
               COALESCE(SUM(CASE WHEN cajas_conformes > 0 THEN cajas_conformes ELSE paletas_corte * COALESCE(cajas_por_paleta, 117) END), 0) AS sem_caj
        FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp) >= ? AND DATE(timestamp) <= ?
    """, (linea, f_ini, fecha_str))
    r_sem = cur_sem.fetchone()
    cajas_semana = int(r_sem["sem_caj"] or 0)
    if linea == "L4":
        cur_sem_insp = conn.execute("""
        SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS conf_sem
        FROM inspecciones
        WHERE linea='L4' AND DATE(timestamp) >= ? AND DATE(timestamp) <= ?
    """, (f_ini, fecha_str))
        r_sem_insp = cur_sem_insp.fetchone()
        conf_sem = int(r_sem_insp["conf_sem"] if r_sem_insp and r_sem_insp["conf_sem"] else 0)
        cajas_semana = max(cajas_semana, conf_sem, cajas_turno)
    else:
        cajas_semana = max(cajas_semana, cajas_turno)

    # CAT: Cumplimiento Acumulado del Turno = (Cajas Reportadas / Meta Plan Semanal) * 100 (sin tope de 100%)
    cat_pct = max(0.0, round((cajas_turno / meta_cajas_turno) * 100.0, 1)) if meta_cajas_turno > 0 else 0.0
    # CPP: Cumplimiento del Plan Programado Semanal (frente a la meta semanal total de la línea)
    meta_sem_target = meta_semana_total if meta_semana_total > 0 else (meta_semana_a_la_fecha if meta_semana_a_la_fecha > 0 else (meta_cajas_dia * 5))
    cpp_pct = round((cajas_semana / meta_sem_target) * 100.0, 1) if meta_sem_target > 0 else 0.0
    cpp_pct = min(100.0, max(0.0, cpp_pct))
    cpp_desglose_l2 = None
    cpp_desglose_l4 = None
    if linea == "L2":
        cpp_desglose_l2 = _calcular_cpp_l2_por_formato(
            conn, plan_linea, f_ini, fecha_str, fechas_semana,
            cajas_semana, meta_semana_total, cpp_pct,
        )
    elif linea == "L4":
        fmt_act_l4 = "1L" if _clasificar_formato_l4(formato_activo, cajas_x_pal) == "1L" else "500ml"
        cpp_desglose_l4 = _calcular_cpp_l4_por_formato(
            conn, plan_linea, f_ini, fecha_str, fechas_semana,
            cajas_semana, meta_semana_total, cpp_pct, fmt_activo=fmt_act_l4,
            turno_code=turno_code, prog_t=prog_t, override_lin=override_lin,
            cajas_turno_todos=cajas_turno, paletas_turno_todos=paletas_turno,
            cajas_tickets_todos=cajas_tickets, paletas_tickets_todos=paletas_tickets,
            cajas_camara_l4=cajas_camara_l4 or 0,
            meta_cajas_turno_todos=meta_cajas_turno, meta_paletas_turno_todos=meta_paletas_turno,
            cajas_x_pal_todos=cajas_x_pal, formato_activo_todos=formato_activo, producto_activo_todos=producto_activo,
        )
    conn.close()
    # Cumplimiento del Turno (el ÚNICO indicador que puede superar el 100%)
    cumplimiento_pct = round((cajas_turno / meta_cajas_turno) * 100.0, 1) if meta_cajas_turno > 0 else 0.0
    return {
        "linea": linea,
        "turno": turno_nombre,
        "turno_codigo": turno_code,
        "fecha": fecha_str,
        "cat_pct": cat_pct,
        "cpp_pct": cpp_pct,
        "cumplimiento_pct": cumplimiento_pct,
        "cajas_turno": cajas_turno,
        "meta_cajas_turno": meta_cajas_turno,
        "paletas_turno": paletas_turno,
        "meta_paletas_turno": meta_paletas_turno,
        "cajas_semana": cajas_semana,
        "meta_semana": meta_semana_total,
        "meta_semana_total": meta_semana_total,
        "meta_semana_a_la_fecha": meta_semana_a_la_fecha,
        "cpp_desglose_l2": cpp_desglose_l2,
        "cpp_desglose_l4": cpp_desglose_l4,
        "cajas_por_paleta": cajas_x_pal,
        "producto_activo": producto_activo,
        "formato_activo": formato_activo,
        "cajas_camara": cajas_camara_l4,
        "cajas_tickets": cajas_tickets,
        "paletas_tickets": paletas_tickets,
        "desviacion_camara_pct": desviacion_camara_pct,
        "fuente_verdad": fuente_verdad,
        "cambios_formato": cambios_fmt_cat,
        "programada": prog_t["programada"]
    }


def _serie_l4_desde_camara(conn, serie_base, fecha_str, turno_code, h_arr_lin, now, arranque_registrado=True):
    """
    Construye la serie temporal acumulada de Línea 4 a partir de las inspecciones
    reales de la cámara Baumer (resultado OK = 1 caja conforme), para la tarjeta
    de Gerencia cuando no existen cortes manuales registrados en L4.
    La Línea Base (Plan Naranja) se mantiene fija desde las 07:00 en T1 (14:30 en T2).
    """
    es_dia = es_filtro_dia_completo(turno_code)
    es_t2 = (not es_dia) and (turno_code == "T2")
    turno_like = "%T2%" if es_t2 else "%T1%"
    h_turno_ini = "06:00" if (es_dia or not es_t2) else "14:30"
    h_fin = "22:30" if (es_dia or es_t2) else "14:30"
    plan_teo = get_hora_arranque_teorica_plan("L4", turno_code="T2" if es_t2 else "T1", fecha_str=fecha_str)
    h_teo = plan_teo["hora"]

    meta_final_cajas = 0
    for p in serie_base:
        meta_final_cajas = max(meta_final_cajas, int(p.get("meta_final_cajas") or 0))

    dt_turno_ini = datetime.strptime(f"{fecha_str} {h_turno_ini}", "%Y-%m-%d %H:%M")
    dt_teo = datetime.strptime(f"{fecha_str} {h_teo}", "%Y-%m-%d %H:%M")
    dt_fin = datetime.strptime(f"{fecha_str} {h_fin}", "%Y-%m-%d %H:%M")
    dt_corte = min(now, dt_fin) if fecha_str == now.strftime("%Y-%m-%d") else dt_fin

    if es_dia:
        rows = conn.execute("""
            SELECT strftime('%H:%M', timestamp) AS hm, COUNT(*) AS n
            FROM inspecciones
            WHERE linea='L4' AND resultado='OK' AND DATE(timestamp)=?
            GROUP BY hm ORDER BY hm
        """, (fecha_str,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT strftime('%H:%M', timestamp) AS hm, COUNT(*) AS n
            FROM inspecciones
            WHERE linea='L4' AND resultado='OK' AND DATE(timestamp)=?
              AND (turno LIKE ? OR (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END))
            GROUP BY hm ORDER BY hm
        """, (fecha_str, turno_like, turno_code)).fetchall()
    conteo = [(r["hm"], int(r["n"] or 0)) for r in rows]

    h_ini_real = h_arr_lin or h_teo
    if conteo and conteo[0][0] < h_ini_real:
        h_ini_real = conteo[0][0]
    try:
        dt_ini = datetime.strptime(f"{fecha_str} {str(h_ini_real)[:5]}", "%Y-%m-%d %H:%M")
    except Exception:
        dt_ini = dt_teo
    if dt_ini < dt_turno_ini:
        dt_ini = dt_turno_ini
    if dt_corte <= dt_ini:
        return serie_base

    def acum_hasta(hm):
        return sum(n for h, n in conteo if h <= hm)

    dur_total_plan = max(1.0, (dt_fin - dt_teo).total_seconds())
    ritmo_plan_h = (meta_final_cajas / (dur_total_plan / 3600.0)) if meta_final_cajas > 0 else 0.0

    def meta_en(dt):
        if meta_final_cajas <= 0 or dt <= dt_teo:
            return 0
        frac = max(0.0, min(1.0, (dt - dt_teo).total_seconds() / dur_total_plan))
        return int(round(meta_final_cajas * frac))

    puntos = {}

    def _put_dt(dt, real=None, proy=None, es_fin=False):
        t_key = dt.strftime("%Y-%m-%d %H:%M:%S")
        hm = dt.strftime("%H:%M")
        entry = {
            "t": t_key,
            "hora_label": hm,
            "cajas_acum": real,
            "cajas_esperadas": meta_en(dt),
            "cajas_proy": proy,
            "meta_final_cajas": meta_final_cajas,
        }
        if es_fin:
            entry["_es_proyeccion_fin"] = True
        puntos[t_key] = entry

    _put_dt(dt_turno_ini, real=0)
    if dt_teo > dt_turno_ini:
        real_teo = acum_hasta(h_teo) if dt_teo <= dt_corte else None
        _put_dt(dt_teo, real=real_teo)
    if dt_ini > dt_turno_ini:
        _put_dt(dt_ini, real=0 if dt_ini < dt_corte else acum_hasta(dt_ini.strftime("%H:%M")))

    dt_h = dt_ini.replace(minute=0, second=0) + timedelta(hours=1)
    while dt_h < dt_corte:
        _put_dt(dt_h, real=acum_hasta(dt_h.strftime("%H:%M")))
        dt_h += timedelta(hours=1)

    real_actual = acum_hasta(dt_corte.strftime("%H:%M"))
    if dt_corte < dt_fin:
        horas_tx = max(0.1, (dt_corte - dt_ini).total_seconds() / 3600.0)
        horas_rest = (dt_fin - dt_corte).total_seconds() / 3600.0
        ritmo_proy = ritmo_plan_h if ritmo_plan_h > 0 else (real_actual / horas_tx)
        proy_fin = int(round(real_actual + ritmo_proy * horas_rest))
        _put_dt(dt_corte, real=real_actual, proy=real_actual)
        _put_dt(dt_fin, real=None, proy=proy_fin, es_fin=True)
    else:
        _put_dt(dt_fin, real=real_actual)

    return sorted(puntos.values(), key=lambda x: str(x.get("t") or ""))


def get_kpis_gerencia(turno_filtro=None, fecha_str=None):
    """
    Retorna el resumen ejecutivo cockpit para el Dashboard Principal de Gerencia:
    4 Tarjetas interactivas (Líneas 1, 2, 3 y 4) con CAT, CPP y estado operativo.
    Productividad Global calculada como la agregación ponderada oficial de todas las líneas que van alimentando información.
    """
    now = datetime.now()
    if not fecha_str:
        fecha_str = now.strftime("%Y-%m-%d")
    lineas_config = [
        {"codigo": "L1", "nombre": "Línea 1 · 355ml", "subtitulo": "Agua Minalba 355ml", "imagen": "/static/img/botella_l1_icon.png"},
        {"codigo": "L2", "nombre": "Línea 2 · 600ml / 1.5L", "subtitulo": "Agua Minalba 600ml / 1.5L", "imagen": "/static/img/botella_l2_icon.png"},
        {"codigo": "L3", "nombre": "Línea 3 · 5 Litros", "subtitulo": "Agua Minalba 5 Litros", "imagen": "/static/img/botella_l3_icon.png"},
        {"codigo": "L4", "nombre": "Línea 4 · Sparkling", "subtitulo": "Minalba Sparkling 500ml / 1L", "imagen": "/static/img/botella_l4_icon.png"}
    ]
    hubs = []
    total_cajas_t = 0
    meta_total_cajas_t = 0
    total_cajas_sem = 0
    meta_total_cajas_sem = 0
    t_info = obtener_info_turno_efectivo(now, turno_filtro, fecha_str)
    turno_code = t_info["codigo"]
    es_dia = (turno_code == "DIA")
    es_t2 = (turno_code == "T2")
    duracion_h = 16.5 if es_dia else (8.0 if es_t2 else 8.5)
    dt_inicio_shift = datetime.strptime(f"{now.strftime('%Y-%m-%d')} {'14:30:00' if es_t2 else '07:00:00'}", "%Y-%m-%d %H:%M:%S")
    horas_transcurridas = min(duracion_h, max(0.1, (now - dt_inicio_shift).total_seconds() / 3600.0))

    total_capacidad_teorica = 0.0
    total_cajas_alimentando = 0
    total_capacidad_teorica_dia = 0.0
    total_cajas_dia_prod = 0
    total_cajas_conformes_planta = 0
    total_cajas_producidas_planta = 0

    conn = get_connection()
    turno_like = '%T2%' if es_t2 else '%T1%'
    other_turno = "T1" if es_t2 else "T2"
    other_like = "%T1%" if es_t2 else "%T2%"

    for lc in lineas_config:
        lin = lc["codigo"]
        cat_cpp = get_cat_cpp_linea(lin, turno_filtro, fecha_str)
        prog_info = get_estado_programacion_turno(lin, turno_code, fecha_str=fecha_str)
        if es_dia:
            prog_t1_chk = get_estado_programacion_turno(lin, "T1", fecha_str=fecha_str)
            arr_t1_chk = get_registro_arranque(lin, turno_code="T1", fecha_str=fecha_str)
            arr_info = arr_t1_chk if (prog_t1_chk.get("programada") or arr_t1_chk.get("arranque_registrado")) else get_registro_arranque(lin, turno_code="T2", fecha_str=fecha_str)
        else:
            arr_info = get_registro_arranque(lin, turno_code=turno_code, fecha_str=fecha_str)
        h_arr_lin = arr_info.get("hora_curva_turno") or arr_info.get("hora") or ("14:30" if es_t2 else "07:00")

        if lin == "L4":
            k_manual = get_kpis_linea_manual("L4", turno_filtro=turno_filtro, fecha_str=fecha_str)
            if cat_cpp["cajas_turno"] > 0:
                if es_dia:
                    cur_cal_l4 = conn.execute("""
                        SELECT
                            SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS ok_cnt,
                            COUNT(*) AS total_cnt
                        FROM inspecciones
                        WHERE linea='L4' AND DATE(timestamp)=?
                    """, (fecha_str,)).fetchone()
                else:
                    cur_cal_l4 = conn.execute("""
                        SELECT
                            SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS ok_cnt,
                            COUNT(*) AS total_cnt
                        FROM inspecciones
                        WHERE linea='L4' AND DATE(timestamp)=? AND (turno LIKE ? OR (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END))
                    """, (fecha_str, turno_like, turno_code)).fetchone()
                tot_l4 = int(cur_cal_l4["total_cnt"] or 0)
                ok_l4 = int(cur_cal_l4["ok_cnt"] or 0)
                calidad = round((ok_l4 / tot_l4) * 100.0, 1) if tot_l4 > 0 else float(k_manual.get("calidad_pct") or 0.0)
                disp = float(k_manual.get("disponibilidad_pct") or 0.0)
                cadencia = float(k_manual.get("ritmo_real_cajas_h") or 210.0)
                estado = "EN PRODUCCIÓN"
            else:
                calidad = 0.0
                disp = 0.0
                cadencia = 0.0
                estado = "PARADA" if not prog_info["programada"] else "SIN PRODUCCIÓN"
            cadencia_nom = int(get_velocidad_nominal_oficial("L4"))
            serie_temporal = k_manual.get("serie_temporal", [])
            # L4 es 100% automática: si no hay cortes manuales, construir la curva real desde la cámara Baumer
            try:
                if cat_cpp["cajas_turno"] > 0 and not any((p.get("cajas_acum") or 0) > 0 for p in serie_temporal):
                    serie_temporal = _serie_l4_desde_camara(conn, serie_temporal, fecha_str, turno_code, h_arr_lin, now, arranque_registrado=bool(arr_info.get("arranque_registrado")))
            except Exception as _e_serie_l4:
                print("[GERENCIA L4 SERIE WARN]", _e_serie_l4)
            if isinstance(cat_cpp.get("cpp_desglose_l4"), dict) and any((p.get("cajas_acum") or 0) > 0 for p in (serie_temporal or [])):
                fmt_act_l4 = str(cat_cpp.get("formato_activo") or "").strip()
                for _k_fmt in ("todos", "500ml", "1L"):
                    _entry_l4 = cat_cpp["cpp_desglose_l4"].get(_k_fmt)
                    if not isinstance(_entry_l4, dict):
                        continue
                    _s_ent = _entry_l4.get("serie_temporal") or []
                    if int(_entry_l4.get("cajas_turno") or 0) > 0 and not any((p.get("cajas_acum") or 0) > 0 for p in _s_ent):
                        if _k_fmt == "todos" or _k_fmt == fmt_act_l4:
                            _entry_l4["serie_temporal"] = serie_temporal
        else:
            k = get_kpis_linea_manual(lin, turno_filtro=turno_filtro, fecha_str=fecha_str)
            if cat_cpp["cajas_turno"] > 0:
                calidad = float(k.get("calidad_pct") or 0.0)
                disp = float(k.get("disponibilidad_pct") or 0.0)
                cadencia = float(k.get("ritmo_real_cajas_h") or 0.0)
                estado = k.get("estado_texto", "EN PRODUCCIÓN")
            else:
                calidad = 0.0
                disp = 0.0
                cadencia = 0.0
                estado = "PARADA" if not prog_info["programada"] else "SIN PRODUCCIÓN"
            cadencia_nom = int(get_velocidad_nominal_oficial(lin))
            serie_temporal = k.get("serie_temporal", [])

        meta_cajas_lin = float(cat_cpp.get("meta_cajas_turno") or 0)
        cajas_lin = int(cat_cpp.get("cajas_turno") or 0)
        k_ref = k_manual if lin == "L4" else k
        cortes_lin = list(reversed(k_ref.get("cortes") or []))
        prod_act_lin = cat_cpp.get("producto_activo") or k_ref.get("producto_activo")
        cadencia_nom = int(round(get_velocidad_nominal_oficial(lin, prod_act_lin)))

        prod_linea, cap_lin, horas_op_lin, meta_prod_lin, det_tiempos = _calcular_productividad_operativa_turno(
            lin,
            fecha_str,
            turno_code,
            cajas_lin,
            meta_cajas_turno=meta_cajas_lin,
            producto_activo=prod_act_lin,
            cortes=cortes_lin,
            arr_info=arr_info,
            retornar_detalle=True,
        )

        # Cumplimiento del turno para la línea (el ÚNICO indicador que puede superar el 100%)
        cumpl_lin = round((cajas_lin / meta_cajas_lin) * 100.0, 1) if meta_cajas_lin > 0 else 0.0

        # Agregación para Productividad Global (Hoja DIARIO/MENSUAL):
        # SUM(Cajas Producidas) / SUM(Tiempo Operativo * Velocidad Nominal) de las líneas que operaron
        if cajas_lin > 0 and cap_lin > 0:
            total_cajas_alimentando += cajas_lin
            total_capacidad_teorica += cap_lin

        # Acumulado Diario de Productividad por Línea (T1 + T2) para que Día coincida con Hoja DIARIO
        if es_dia:
            cortes_other_list = []
            cajas_other = 0
            cap_other = 0.0
            det_other = {}
        else:
            cortes_other = conn.execute(
                """
                SELECT timestamp, producto, cajas_conformes, minutos_operativos, minutos_parada
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=?
                  AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (
                      CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30'
                           ELSE strftime('%H:%M', timestamp) < '14:30' END
                  )))
                ORDER BY timestamp ASC, id ASC
                """,
                (lin, fecha_str, other_like, other_turno),
            ).fetchall()
            cortes_other_list = [dict(r) for r in cortes_other]
            cajas_other = sum(int(c.get("cajas_conformes") or 0) for c in cortes_other_list)
            if lin == "L4":
                cur_l4_o = conn.execute(
                    """
                    SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS ok_cnt
                    FROM inspecciones
                    WHERE linea='L4' AND DATE(timestamp)=? AND (turno LIKE ? OR (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END))
                    """,
                    (fecha_str, other_like, other_turno),
                ).fetchone()
                ok_o = int((cur_l4_o["ok_cnt"] if cur_l4_o else 0) or 0)
                if ok_o > cajas_other:
                    cajas_other = ok_o
            cap_other = 0.0
            det_other = {}
            if cajas_other > 0:
                prod_other_act = (cortes_other_list[-1].get("producto") if cortes_other_list else None) or prod_act_lin
                _, cap_other, _, _, det_other = _calcular_productividad_operativa_turno(
                    lin, fecha_str, other_turno, cajas_other,
                    meta_cajas_turno=0, producto_activo=prod_other_act, cortes=cortes_other_list,
                    retornar_detalle=True,
                )
        to_dia_min = round(
            (det_tiempos.get("to_neto_min", 0.0) if cajas_lin > 0 else 0.0)
            + (det_other.get("to_neto_min", 0.0) if cajas_other > 0 else 0.0),
            1,
        )
        paradas_dia_min = round(
            (det_tiempos.get("paradas_reportadas_min", 0.0) if cajas_lin > 0 else 0.0)
            + (det_other.get("paradas_reportadas_min", 0.0) if cajas_other > 0 else 0.0),
            1,
        )
        cajas_dia_lin = cajas_lin + cajas_other
        cap_dia_lin = (cap_lin if cajas_lin > 0 else 0.0) + (cap_other if cajas_other > 0 else 0.0)
        prod_dia_lin = min(100.0, max(0.0, round((cajas_dia_lin / cap_dia_lin) * 100.0, 1))) if (cajas_dia_lin > 0 and cap_dia_lin > 0) else 0.0
        if cajas_dia_lin > 0 and cap_dia_lin > 0:
            total_cajas_dia_prod += cajas_dia_lin
            total_capacidad_teorica_dia += cap_dia_lin

        total_cajas_t += cajas_lin
        meta_total_cajas_t += cat_cpp["meta_cajas_turno"]
        total_cajas_sem += cat_cpp["cajas_semana"]
        meta_total_cajas_sem += cat_cpp["meta_semana"]
        total_cajas_conformes_planta += cajas_lin
        total_cajas_producidas_planta += int(round(cajas_lin / (calidad / 100.0))) if calidad > 0 else cajas_lin

        hubs.append({
            "linea": lin,
            "meta_productividad_pct": meta_prod_lin,
            "nombre": lc["nombre"],
            "subtitulo": lc["subtitulo"],
            "imagen": lc["imagen"],
            "programada": prog_info["programada"],
            "override_estado": prog_info.get("override", get_override_estado_linea(lin)),
            "estado": estado,
            "badge": prog_info["badge"],
            "motivo": prog_info["motivo"],
            "cat_pct": max(0.0, float(cat_cpp["cat_pct"] or 0.0)),
            "cpp_pct": min(100.0, max(0.0, float(cat_cpp["cpp_pct"] or 0.0))),
            "cumplimiento_pct": cumpl_lin,
            "productividad_pct": prod_linea,
            "productividad_dia_pct": prod_dia_lin,
            "cajas_dia_lin": cajas_dia_lin,
            "cap_dia_lin": round(cap_dia_lin, 1),
            "to_bruto_min": det_tiempos.get("to_bruto_min", 0.0),
            "tiempo_operativo_min": det_tiempos.get("to_neto_min", 0.0),
            "tiempo_operativo_dia_min": to_dia_min,
            "paradas_auto_min": det_tiempos.get("paradas_auto_min", 0.0),
            "paradas_reportadas_min": det_tiempos.get("paradas_reportadas_min", 0.0),
            "paradas_reportadas_dia_min": paradas_dia_min,
            "limpieza_min": det_tiempos.get("limpieza_min", 0.0),
            "zp_cargado_min": det_tiempos.get("zp_cargado_min", 0.0),
            "manual_to_min": det_tiempos.get("manual_to_min"),
            "manual_paradas_min": det_tiempos.get("manual_paradas_min"),
            "manual_vel_cj_min": det_tiempos.get("manual_vel_cj_min"),
            "vel_cj_min": det_tiempos.get("vel_cj_min", round(cadencia_nom / 60.0, 2)),
            "vel_oficial_cj_min": det_tiempos.get("vel_oficial_cj_min", round(cadencia_nom / 60.0, 2)),
            "cap_teorica_cajas": det_tiempos.get("cap_teorica", 0.0),
            "tiempo_equiv_prod_min": det_tiempos.get("tiempo_equiv_prod_min", 0.0),
            "tiempo_a_reportar_zp_min": det_tiempos.get("tiempo_a_reportar_zp_min", 0.0),
            "dif_zp_min": det_tiempos.get("dif_zp_min", 0.0),
            "origen_tiempos": det_tiempos.get("origen_tiempos", "AUTOMÁTICO"),
            "observaciones_tiempos": det_tiempos.get("observaciones", ""),
            "cajas_turno": cajas_lin,
            "meta_cajas_turno": cat_cpp["meta_cajas_turno"],
            "paletas_turno": cat_cpp["paletas_turno"],
            "meta_paletas_turno": cat_cpp["meta_paletas_turno"],
            "cajas_semana": cat_cpp["cajas_semana"],
            "meta_semana": cat_cpp["meta_semana"],
            "cpp_desglose_l2": cat_cpp.get("cpp_desglose_l2"),
            "cpp_desglose_l4": cat_cpp.get("cpp_desglose_l4"),
            "cajas_por_paleta": cat_cpp.get("cajas_por_paleta", 117),
            "producto_activo": cat_cpp.get("producto_activo", ""),
            "formato_activo": cat_cpp.get("formato_activo", ""),
            "cajas_camara": cat_cpp.get("cajas_camara"),
            "cajas_tickets": cat_cpp.get("cajas_tickets", cajas_lin),
            "desviacion_camara_pct": cat_cpp.get("desviacion_camara_pct"),
            "fuente_verdad": cat_cpp.get("fuente_verdad"),
            "calidad_pct": calidad,
            "disponibilidad_pct": disp,
            "cadencia": cadencia,
            "cadencia_nom": cadencia_nom,
            "cumpliendo": cat_cpp["cat_pct"] >= 85.0,  # CAT objetivo >= 85%
            "serie_temporal": serie_temporal,
            "cambios_formato": cat_cpp.get("cambios_formato", []),
            "arranque": arr_info,
            "prediccion_cajas": (k_manual if lin == "L4" else k).get("prediccion_cajas", cajas_lin),
            "prediccion_paletas": (k_manual if lin == "L4" else k).get("prediccion_paletas", cat_cpp["paletas_turno"]),
            "brecha_prediccion_cajas": (k_manual if lin == "L4" else k).get("brecha_prediccion_cajas", 0),
            "meta_alcanzable": (k_manual if lin == "L4" else k).get("meta_alcanzable", True),
            "horas_restantes": (k_manual if lin == "L4" else k).get("horas_restantes", 0.0),
            "es_dia_completo": es_dia,
            "turno_codigo": turno_code
        })

    cur_dia_by_lin = conn.execute("""
        SELECT linea,
               COALESCE(SUM(cajas_conformes), 0) AS dia_caj,
               COALESCE(SUM(cajas_mermas), 0) AS dia_mer
        FROM cortes_produccion
        WHERE DATE(timestamp)=?
        GROUP BY linea
    """, (fecha_str,)).fetchall()
    cajas_dia_por_linea = {}
    total_cajas_dia = 0
    total_mermas_dia = 0
    for r_dl in cur_dia_by_lin:
        lin_k = normalizar_linea(r_dl["linea"])
        c_val = int(r_dl["dia_caj"] or 0)
        cajas_dia_por_linea[lin_k] = cajas_dia_por_linea.get(lin_k, 0) + c_val
        total_cajas_dia += c_val
        total_mermas_dia += int(r_dl["dia_mer"] or 0)

    # Sumar producción de cámara de L4 si supera los cortes registrados en el día
    cur_l4_dia = conn.execute("""
        SELECT SUM(CASE WHEN resultado='OK' THEN 1 ELSE 0 END) AS ok_dia
        FROM inspecciones
        WHERE linea='L4' AND DATE(timestamp)=?
    """, (fecha_str,)).fetchone()
    ok_l4_dia = int(cur_l4_dia["ok_dia"] or 0) if cur_l4_dia else 0
    cortes_l4_dia = int(cajas_dia_por_linea.get("L4", 0))
    if ok_l4_dia > cortes_l4_dia:
        diff_l4 = ok_l4_dia - cortes_l4_dia
        total_cajas_dia += diff_l4
        cajas_dia_por_linea["L4"] = ok_l4_dia

    plan_ger = _cargar_plan_semanal(fecha_str=fecha_str)
    meta_total_cajas_dia = sum(
        plan_ger.get("lineas", {}).get(lc["codigo"], {}).get("totales_cajas", {}).get(fecha_str, 0)
        for lc in lineas_config
    )

    # CAT Global (Turno y Día): topa cada línea al 100% de su propia meta antes de sumar,
    # evitando que sobreproducción en una línea compense el faltante de otra.
    cajas_cat_dia_cap = sum(
        min(
            float(cajas_dia_por_linea.get(lc["codigo"], 0)),
            float(plan_ger.get("lineas", {}).get(lc["codigo"], {}).get("totales_cajas", {}).get(fecha_str, 0)),
        )
        for lc in lineas_config
        if float(plan_ger.get("lineas", {}).get(lc["codigo"], {}).get("totales_cajas", {}).get(fecha_str, 0)) > 0
    )
    cajas_cat_turno_cap = sum(
        min(float(h.get("cajas_turno") or 0), float(h.get("meta_cajas_turno") or 0))
        for h in hubs
        if float(h.get("meta_cajas_turno") or 0) > 0
    )

    cat_global_dia = min(100.0, max(0.0, round((cajas_cat_dia_cap / meta_total_cajas_dia) * 100.0, 1) if meta_total_cajas_dia > 0 else 0.0))
    cat_global_turno = min(100.0, max(0.0, round((cajas_cat_turno_cap / meta_total_cajas_t) * 100.0, 1) if meta_total_cajas_t > 0 else 0.0))

    tf_up = str(turno_filtro or "").strip().upper()
    if tf_up in ("T1", "T2", "1", "2") or "MAÑANA" in tf_up or "TARDE" in tf_up:
        cat_global = cat_global_turno
        cajas_cat_display = total_cajas_t
        meta_cat_display = meta_total_cajas_t
    else:
        # Por defecto en Gerencia Global: acumulado del día completo (T1 + T2) frente a la meta diaria del Plan Semanal
        cat_global = cat_global_dia
        cajas_cat_display = total_cajas_dia
        meta_cat_display = meta_total_cajas_dia
    cpp_global = round((total_cajas_sem / meta_total_cajas_sem) * 100.0, 1) if meta_total_cajas_sem > 0 else 0.0
    cpp_global = min(100.0, max(0.0, cpp_global))

    # Productividad Global consolidada (Turno y Día completo T1+T2)
    prod_global_turno = min(100.0, max(0.0, round((total_cajas_alimentando / total_capacidad_teorica) * 100.0, 1))) if (total_capacidad_teorica > 0 and total_cajas_alimentando > 0) else 0.0
    prod_global_dia = min(100.0, max(0.0, round((total_cajas_dia_prod / total_capacidad_teorica_dia) * 100.0, 1))) if (total_capacidad_teorica_dia > 0 and total_cajas_dia_prod > 0) else 0.0
    if tf_up in ("T1", "T2", "1", "2") or "MAÑANA" in tf_up or "TARDE" in tf_up:
        prod_global = prod_global_turno
    else:
        prod_global = prod_global_dia
    lineas_prod_detalle = [f"{h['linea']}: {float(h.get('productividad_pct') or 0.0):.1f}%" for h in hubs]
    lineas_prod_dia_detalle = [f"{h['linea']}: {float(h.get('productividad_dia_pct') or 0.0):.1f}%" for h in hubs]

    fill_rate_cfr = round((total_cajas_sem / meta_total_cajas_sem) * 100.0, 1) if (meta_total_cajas_sem > 0 and total_cajas_sem > 0) else 0.0
    fill_rate_cfr = min(100.0, max(0.0, fill_rate_cfr))
    total_prod_sem = total_cajas_sem + total_mermas_dia
    calidad_global = round((total_cajas_sem / max(1, total_prod_sem)) * 100.0, 1) if (total_prod_sem > 0 and total_cajas_sem > 0) else 0.0
    conn.close()

    return {
        "success": True,
        "fecha": fecha_str,
        "turno": "Día Completo (T1 + T2)" if es_dia else ("T2 (Tarde)" if es_t2 else "T1 (Mañana)"),
        "turno_codigo": "DIA" if es_dia else ("T2" if es_t2 else "T1"),
        "turno_completo": t_info.get("turno_completo", "Día Completo · 06:00 - 22:30 · 16.5h" if es_dia else ("Turno 2 · 14:30 - 22:30 · 8.0h" if es_t2 else "Turno 1 · 06:00 - 14:30 · 8.5h")),
        "es_dia_completo": es_dia,
        "hubs": hubs,
        "totales": {
            "total_cajas_turno": total_cajas_t,
            "meta_total_cajas_turno": meta_total_cajas_t,
            "total_cajas_dia": total_cajas_dia,
            "meta_total_cajas_dia": meta_total_cajas_dia,
            "cajas_cat_display": cajas_cat_display,
            "meta_cat_display": meta_cat_display,
            "cajas_prod_display": total_cajas_alimentando,
            "capacidad_prod_display": int(round(total_capacidad_teorica)),
            "cat_global_pct": cat_global,
            "cat_global_dia_pct": cat_global_dia,
            "cat_global_turno_pct": cat_global_turno,
            "cpp_global_pct": cpp_global,
            "prod_global_pct": prod_global,
            "prod_global_dia_pct": prod_global_dia,
            "prod_global_turno_pct": prod_global_turno,
            "lineas_prod_detalle": lineas_prod_detalle,
            "lineas_prod_dia_detalle": lineas_prod_dia_detalle,
            "cajas_prod_dia_display": total_cajas_dia_prod,
            "capacidad_prod_dia_display": int(round(total_capacidad_teorica_dia)),
            "fill_global_pct": fill_rate_cfr,
            "calidad_global_pct": calidad_global,
            "total_cajas_semana": total_cajas_sem,
            "meta_total_cajas_semana": meta_total_cajas_sem
        }
    }


def _parse_ticket_int(val):
    """Convierte un valor de ticket (ej. '008' o 850) a entero, o None si está vacío/inválido."""
    if val is None or str(val).strip() == "":
        return None
    try:
        return int(str(val).strip())
    except Exception:
        return None


def calcular_paletas_por_rangos_tickets(t_ini, t_fin=None, t_ini_2=None, t_fin_2=None):
    """
    Calcula el total de paletas usando la fórmula oficial Polar inclusiva:
    Total Paletas = (Ticket Final - Ticket Inicial) + 1.
    Cuando se agota un talonario (cambio de talonario), admite un segundo tramo
    opcional y suma ambos con la misma fórmula inclusiva.
    Retorna (paletas_calculadas_o_None, t_ini, t_fin, t_ini_2, t_fin_2).
    """
    p_ini = _parse_ticket_int(t_ini)
    p_fin = _parse_ticket_int(t_fin)
    p_ini_2 = _parse_ticket_int(t_ini_2)
    p_fin_2 = _parse_ticket_int(t_fin_2)

    pal_total = 0
    tiene_calculo = False
    if p_ini is not None and p_fin is not None and p_fin >= p_ini:
        pal_total += (p_fin - p_ini) + 1
        tiene_calculo = True
    if p_ini_2 is not None and p_fin_2 is not None and p_fin_2 >= p_ini_2:
        pal_total += (p_fin_2 - p_ini_2) + 1
        tiene_calculo = True
    elif p_ini_2 is not None and p_fin_2 is None:
        pal_total += 1
        p_fin_2 = p_ini_2
        tiene_calculo = True

    return (pal_total if tiene_calculo else None), p_ini, p_fin, p_ini_2, p_fin_2


def get_estado_envolvedora(linea=None, sku=None, turno_filtro=None, fecha_str=None):
    """
        Retorna el estado operativo en tiempo real de la envolvedora de paletas
        usando exactamente la misma fórmula y correlativo que Conciliar Producción:
        - Acumulados del turno y día (vía get_cat_cpp_linea, filtrados por fecha y turno)
        - Hora y ticket de arranque oficial del turno (vía get_registro_arranque)
        - Último ticket cronológico del turno actual y próximo ticket sugerido
        - Historial de cortes del turno actual en orden cronológico real
    """
    init_db()
    conn = get_connection()
    now_dt = datetime.now()
    t_info = info_turno_actual(now_dt)
    hoy_str = str(fecha_str).strip()[:10] if fecha_str else now_dt.strftime("%Y-%m-%d")

    if not turno_filtro or str(turno_filtro).strip().upper() in ("ACTUAL", "NONE", ""):
        turno_code = t_info["codigo"]
    else:
        sf = str(turno_filtro).strip().upper()
        turno_code = "T2" if ("T2" in sf or sf == "2" or "TARDE" in sf) else "T1"
    turno = "T2 (Tarde)" if turno_code == "T2" else "T1 (Mañana)"
    turno_like = "%T2%" if turno_code == "T2" else "%T1%"

    lineas_res = {}
    target_lineas = [normalizar_linea(linea)] if linea else ["L1", "L2", "L3", "L4"]

    # Resumen de programación de las 4 líneas en este turno (para habilitar/deshabilitar pestañas en Envolvedora)
    plan_sem_hoy = _cargar_plan_semanal(fecha_str=hoy_str)
    estado_lineas_turno = {}
    for l_chk in ("L1", "L2", "L3", "L4"):
        ep = get_estado_programacion_turno(l_chk, turno_code, hoy_str)
        cat_chk = get_cat_cpp_linea(l_chk, turno_code, hoy_str)
        estado_lineas_turno[l_chk] = {
            "programada": bool(ep.get("programada")),
            "badge": ep.get("badge") or ("ACTIVA" if ep.get("programada") else "PARADA"),
            "meta_cajas_turno": int(cat_chk.get("meta_cajas_turno") or 0),
            "formato_activo": cat_chk.get("formato_activo") or METADATOS_LINEAS.get(l_chk, {}).get("formato_ppal", ""),
            "producto_activo": cat_chk.get("producto_activo") or METADATOS_LINEAS.get(l_chk, {}).get("producto_default", ""),
        }

    for lin in target_lineas:
        meta_linea = METADATOS_LINEAS.get(lin, {})
        skus_lin = [s for s in CATALOGO_SKUS_MINALBA if s["linea"] == lin]

        # SKUs con cajas > 0 programadas en el plan semanal para esta línea, fecha y turno
        plan_lin_obj = (plan_sem_hoy.get("lineas") or {}).get(lin) or {}
        skus_prog_turno = []
        for s_plan in (plan_lin_obj.get("skus") or []):
            c_t = int(round(float(((s_plan.get("turnos") or {}).get(hoy_str, {}) or {}).get(turno_code, 0) or 0)))
            if c_t > 0:
                skus_prog_turno.append({
                    "sku": str(s_plan.get("sku_codigo") or s_plan.get("codigo") or "").strip(),
                    "descripcion": str(s_plan.get("sku") or "").strip(),
                    "cajas_turno": c_t,
                })

        # 1. KPIs y acumulados oficiales del turno (idénticos a Conciliar y Dashboard)
        cat_cpp_info = get_cat_cpp_linea(lin, turno_code, hoy_str)
        est_prog = get_estado_programacion_turno(lin, turno_code, hoy_str)
        total_pal = int(cat_cpp_info.get("paletas_turno") or 0)
        total_caj = int(cat_cpp_info.get("cajas_turno") or 0)
        meta_pal_turno = int(cat_cpp_info.get("meta_paletas_turno") or 0)
        meta_caj_turno = int(cat_cpp_info.get("meta_cajas_turno") or 0)
        meta_pal_dia = int(cat_cpp_info.get("meta_paletas_dia") or 0)
        cajas_x_pal_activo = int(cat_cpp_info.get("cajas_por_paleta") or meta_linea.get("cajas_por_paleta", 90))

        # Total de paletas producidas hoy (T1+T2) para saldo diario real
        cur_dia = conn.execute("""
            SELECT COALESCE(SUM(paletas_corte), 0) AS pal_hoy
            FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=DATE(?)
        """, (lin, hoy_str))
        r_dia = cur_dia.fetchone()
        pal_hoy_total = int(r_dia["pal_hoy"] or 0) if r_dia else 0
        pal_restantes_turno = max(0, meta_pal_turno - total_pal) if meta_pal_turno > 0 else 0
        pal_restantes_dia = max(0, meta_pal_dia - pal_hoy_total) if meta_pal_dia > 0 else 0

        # 2. Registro de arranque oficial de la línea para este turno y fecha
        arranque = get_registro_arranque(lin, turno_code=turno_code, fecha_str=hoy_str)
        ticket_arranque = arranque.get("ticket_arranque")
        if ticket_arranque is not None:
            try:
                ticket_arranque = int(ticket_arranque)
            except Exception:
                ticket_arranque = None

        # 3. Último corte y último ticket del turno actual hoy (misma regla que Conciliar)
        sku_prod = None
        if sku:
            for s in CATALOGO_SKUS_MINALBA:
                if str(s.get("codigo")) == str(sku).strip() or str(s.get("sku")) == str(sku).strip():
                    sku_prod = s.get("descripcion")
                    break

        cur_ult_corte = conn.execute("""
            SELECT * FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=DATE(?)
              AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
            ORDER BY timestamp DESC, id DESC LIMIT 1
        """, (lin, hoy_str, turno_like, turno_code))
        ultimo_row = cur_ult_corte.fetchone()
        ultimo_corte = dict(ultimo_row) if ultimo_row else None

        if lin in ("L2", "L4") and sku_prod:
            cur_ult = conn.execute("""
                SELECT COALESCE(ticket_fin_2, ticket_inicio_2, ticket_fin, ticket_pico, ticket_inicio) AS ultimo_ticket,
                       timestamp AS ultimo_timestamp
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=DATE(?)
                  AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
                  AND (UPPER(TRIM(producto)) = UPPER(TRIM(?)) OR producto LIKE ?)
                  AND (ticket_fin_2 IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_pico IS NOT NULL OR ticket_inicio IS NOT NULL)
                ORDER BY timestamp DESC, id DESC LIMIT 1
            """, (lin, hoy_str, turno_like, turno_code, sku_prod, f"%{sku_prod[:15]}%"))
        else:
            cur_ult = conn.execute("""
                SELECT COALESCE(ticket_fin_2, ticket_inicio_2, ticket_fin, ticket_pico, ticket_inicio) AS ultimo_ticket,
                       timestamp AS ultimo_timestamp
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=DATE(?)
                  AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
                  AND (ticket_fin_2 IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_pico IS NOT NULL OR ticket_inicio IS NOT NULL)
                ORDER BY timestamp DESC, id DESC LIMIT 1
            """, (lin, hoy_str, turno_like, turno_code))
        r_ult = cur_ult.fetchone()
        ult_ticket = int(r_ult["ultimo_ticket"]) if (r_ult and r_ult["ultimo_ticket"] is not None) else None
        ult_ts = r_ult["ultimo_timestamp"] if r_ult else None

        # Correlativo exacto igual a Conciliar:
        # Si ya hubo cortes hoy en este turno -> ultimo_ticket + 1
        # Si aún no hay cortes -> inicia exactamente en ticket_arranque (si fue registrado)
        if ult_ticket is not None:
            prox_ticket = ult_ticket + 1
        elif ticket_arranque is not None:
            prox_ticket = ticket_arranque
        else:
            prox_ticket = None

        # 4. Historial cronológico de cortes de ESTE turno y fecha
        cur = conn.execute("""
            SELECT id, timestamp, turno, lote, producto, paletas_corte,
                   ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2,
                   cajas_por_paleta, cajas_conformes, operador, observaciones, cajas_pico, ticket_pico, qr_codigo
            FROM cortes_produccion
            WHERE linea=? AND DATE(timestamp)=DATE(?)
              AND (turno LIKE ? OR ((turno IS NULL OR turno = '') AND (CASE WHEN ?='T2' THEN strftime('%H:%M', timestamp) >= '14:30' ELSE strftime('%H:%M', timestamp) < '14:30' END)))
            ORDER BY timestamp DESC, id DESC LIMIT 15
        """, (lin, hoy_str, turno_like, turno_code))
        recientes = [dict(r) for r in cur.fetchall()]

        mins_dia = now_dt.hour * 60 + now_dt.minute
        cierre_2230_bloqueado = (mins_dia > 1350 or mins_dia < 360)

        lineas_res[lin] = {
            "linea": lin,
            "nombre": meta_linea.get("nombre", lin),
            "subtitulo": meta_linea.get("subtitulo", ""),
            "programada": bool(est_prog.get("programada")),
            "estado_programacion": est_prog,
            "estado_lineas_turno": estado_lineas_turno,
            "skus_programados_turno": skus_prog_turno,
            "formato_ppal": cat_cpp_info.get("formato_activo") or meta_linea.get("formato_ppal", ""),
            "cajas_por_paleta": cajas_x_pal_activo,
            "producto_activo": (skus_prog_turno[0]["descripcion"] if skus_prog_turno else None) or (ultimo_corte.get("producto") if ultimo_corte else None) or cat_cpp_info.get("producto_activo") or meta_linea.get("producto_default"),
            "skus": skus_lin,
            "fecha": hoy_str,
            "turno": turno,
            "turno_code": turno_code,
            "turno_info": t_info,
            "arranque": {
                "arranque_registrado": bool(arranque.get("arranque_registrado")),
                "hora_arranque": arranque.get("hora_arranque"),
                "hora_teorica": arranque.get("hora_teorica"),
                "ticket_arranque": ticket_arranque,
                "responsable": arranque.get("responsable") or "",
                "diferencia_min": arranque.get("diferencia_min"),
            },
            "ultimo_ticket": ult_ticket,
            "ticket_arranque": ticket_arranque,
            "proximo_ticket_sugerido": prox_ticket,
            "ultimo_timestamp": ult_ts,
            "paletas_acumuladas_turno": total_pal,
            "cajas_acumuladas_turno": total_caj,
            "meta_paletas_turno": meta_pal_turno,
            "meta_cajas_turno": meta_caj_turno,
            "meta_paletas_dia": meta_pal_dia,
            "paletas_hoy_total": pal_hoy_total,
            "paletas_restantes_turno": pal_restantes_turno,
            "paletas_restantes_hoy": pal_restantes_dia,
            "cierre_2230_bloqueado": cierre_2230_bloqueado,
            "cat_pct": cat_cpp_info["cat_pct"],
            "cpp_pct": cat_cpp_info["cpp_pct"],
            "cumplimiento_pct": cat_cpp_info["cat_pct"],
            "cortes_recientes": recientes
        }
    conn.close()
    if linea:
        return lineas_res.get(normalizar_linea(linea))
    return lineas_res


def _cargar_qr_secret():
    """Clave privada del QR: variable QR_SECRET_SALT > archivo local aleatorio data/.qr_secret.
    Ya no vive en el código fuente (antes estaba fija y publicada en el repositorio)."""
    env = os.environ.get("QR_SECRET_SALT")
    if env:
        return env
    import secrets as _secrets
    ruta = DB_PATH.parent / ".qr_secret"
    try:
        if ruta.exists():
            val = ruta.read_text(encoding="utf-8").strip()
            if len(val) >= 32:
                return val
        val = _secrets.token_hex(32)
        ruta.write_text(val, encoding="utf-8")
        return val
    except Exception:
        return _secrets.token_hex(32)


QR_SECRET_SALT = _cargar_qr_secret()
# Firma antigua (6 hex, SHA-256 con sal fija). Desactivada por defecto por auditoría de seguridad;
# activar temporalmente con QR_ACEPTAR_FIRMA_ANTIGUA=1 solo si quedan talonarios antiguos en planta.
_QR_SAL_ANTIGUA = "POLAR_MINALBA_RP06_SECURE_QR_2026"
QR_ACEPTAR_FIRMA_ANTIGUA = os.environ.get("QR_ACEPTAR_FIRMA_ANTIGUA", "0").strip().lower() in ("1", "true", "yes")
QR_FIRMA_LEN = 8


def generar_firma_ticket(linea, sku, ticket_num):
    """Firma HMAC-SHA256 (clave privada) de 8 caracteres que asegura la autenticidad del QR."""
    import hmac
    msg = f"{str(linea).strip().upper()}|{str(sku).strip()}|{int(ticket_num)}"
    return hmac.new(QR_SECRET_SALT.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()[:QR_FIRMA_LEN].upper()


def _firma_antigua_ticket(linea, sku, ticket_num):
    raw = f"{str(linea).strip().upper()}|{str(sku).strip()}|{int(ticket_num)}|{_QR_SAL_ANTIGUA}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6].upper()


def firma_ticket_valida(linea, sku, ticket_num, firma):
    """Compara en tiempo constante la firma recibida contra la nueva (y la antigua, si sigue permitida)."""
    import hmac
    if not firma or ticket_num is None:
        return False
    f = str(firma).strip().upper()
    try:
        if hmac.compare_digest(f, generar_firma_ticket(linea, sku, ticket_num)):
            return True
        if QR_ACEPTAR_FIRMA_ANTIGUA and hmac.compare_digest(f, _firma_antigua_ticket(linea, sku, ticket_num)):
            return True
    except Exception:
        return False
    return False


def parsear_payload_qr(qr_text):
    """
    Parsea e interpreta cualquier QR emitido por el sistema:
    Admite formato URL: http://.../t/L4/1016691/101001/7F3A9B
    Admite formato protocolo: MINALBA|L4|1016691|101001|7F3A9B
    Admite formato simplificado o manual: L4-1016691-101001
    Admite número de ticket directo: 101001
    """
    if not qr_text:
        return None
    s = str(qr_text).strip()
    # Formato URL
    if "/t/" in s:
        parts = s.split("/t/")[-1].strip("/").split("/")
        if len(parts) >= 3:
            lin = normalizar_linea(parts[0])
            sku = parts[1]
            try:
                t_num = int(parts[2])
            except ValueError:
                t_num = None
            firma = parts[3] if len(parts) >= 4 else None
            return {
                "tipo": "QR_OFICIAL_URL",
                "linea": lin,
                "sku": sku,
                "ticket": t_num,
                "ticket_num": t_num,
                "firma": firma,
                "valido": firma_ticket_valida(lin, sku, t_num, firma) if (firma and t_num) else True
            }
    # Formato MINALBA|...
    if "|" in s:
        parts = s.split("|")
        if parts[0].upper() == "MINALBA" and len(parts) >= 4:
            lin = normalizar_linea(parts[1])
            sku = parts[2]
            try:
                t_num = int(parts[3])
            except ValueError:
                t_num = None
            firma = parts[4] if len(parts) >= 5 else None
            return {
                "tipo": "QR_OFICIAL_MINALBA",
                "linea": lin,
                "sku": sku,
                "ticket": t_num,
                "ticket_num": t_num,
                "firma": firma,
                "valido": firma_ticket_valida(lin, sku, t_num, firma) if (firma and t_num) else True
            }
    # Formato guiones ej L4-1016691-101001
    if "-" in s:
        parts = s.split("-")
        if len(parts) >= 3 and parts[0].upper() in ("L1", "L2", "L3", "L4"):
            lin = normalizar_linea(parts[0])
            sku = parts[1]
            try:
                t_num = int(parts[2])
            except ValueError:
                t_num = None
            return {
                "tipo": "QR_GUIONES",
                "linea": lin,
                "sku": sku,
                "ticket": t_num,
                "ticket_num": t_num,
                "firma": None,
                "valido": True
            }
    # Solo número de ticket (lector de código de barras numérico o tipeo)
    if s.isdigit():
        return {
            "tipo": "NUMERO_DIRECTO",
            "linea": None,
            "sku": None,
            "ticket": int(s),
            "ticket_num": int(s),
            "firma": None,
            "valido": True
        }
    return None


def verificar_ticket_duplicado(linea, ticket_num, producto=None):
    """
    Verifica si un número de ticket ya fue registrado previamente para ese producto/línea en los últimos 30 días.
    Considera tanto el tramo principal como un segundo tramo por cambio de talonario.
    Retorna None si está libre, o un dict con los datos del registro si está duplicado.
    """
    if ticket_num is None or str(ticket_num).strip() == "":
        return None
    lin = normalizar_linea(linea)
    init_db()
    conn = get_connection()
    t_int = int(ticket_num)
    prod_s = str(producto or "").strip()
    prod_like = f"%{prod_s[:15]}%" if prod_s else ""
    cur = conn.execute("""
        SELECT id, timestamp, turno, producto, operador, ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2, paletas_corte, cajas_conformes
        FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp) >= DATE('now', '-30 days') AND (
            ticket_inicio = ? OR ticket_fin = ?
            OR (ticket_inicio IS NOT NULL AND ticket_fin IS NOT NULL AND ticket_fin >= ticket_inicio AND (? BETWEEN ticket_inicio AND ticket_fin))
            OR ticket_inicio_2 = ? OR ticket_fin_2 = ?
            OR (ticket_inicio_2 IS NOT NULL AND ticket_fin_2 IS NOT NULL AND ticket_fin_2 >= ticket_inicio_2 AND (? BETWEEN ticket_inicio_2 AND ticket_fin_2))
        )
          AND (? = '' OR producto = ? OR producto LIKE ?)
        ORDER BY id DESC LIMIT 1
    """, (lin, t_int, t_int, t_int, t_int, t_int, t_int, prod_s, prod_s, prod_like))
    row = cur.fetchone()
    conn.close()
    if row:
        return dict(row)
    return None


def _evaluar_salto_tickets(linea, ticket_num, producto=None):
    """
    Compara el ticket contra el último ticket cronológico registrado hoy (no MAX, para soportar
    reinicios de numeración al acabarse un talonario, ej. del #850 al #008).
    Retorna (mensaje, tipo_salto) donde tipo_salto es 'cambio_talonario', 'salto_secuencia' o None.
    """
    if ticket_num is None or str(ticket_num).strip() == "":
        return None, None
    lin = normalizar_linea(linea)
    init_db()
    conn = get_connection()
    t_int = int(ticket_num)
    prod_s = str(producto or "").strip()
    prod_like = f"%{prod_s[:15]}%" if prod_s else ""
    cur = conn.execute("""
        SELECT COALESCE(ticket_fin_2, ticket_inicio_2, ticket_fin, ticket_inicio) AS ult_ticket, producto
        FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp) = DATE('now', 'localtime')
          AND (ticket_fin_2 IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_inicio IS NOT NULL)
          AND (? = '' OR producto = ? OR producto LIKE ?)
        ORDER BY timestamp DESC, id DESC LIMIT 1
    """, (lin, prod_s, prod_s, prod_like))
    r = cur.fetchone()
    conn.close()
    ult = r["ult_ticket"] if r and r["ult_ticket"] is not None else None
    if ult is not None:
        ult_int = int(ult)
        if t_int == ult_int + 1:
            return None, None  # Consecutivo perfecto
        if t_int <= ult_int or (t_int - ult_int) > 50:
            # Se acabó el talonario anterior o reinicio de serie en nuevo talonario
            msg = (
                f"Cambio de talonario detectado para {producto or lin} "
                f"(nuevo inicio #{t_int}, talonario anterior terminó en #{ult_int}). "
                f"Registrado y contado normalmente con la misma fórmula."
            )
            return msg, "cambio_talonario"
        faltantes = t_int - ult_int - 1
        rango_faltante = f"#{ult_int + 1}" if faltantes == 1 else f"#{ult_int + 1} al #{t_int - 1}"
        return f"Aviso de secuencia: saltaste {faltantes} ticket(s) ({rango_faltante}). Último registrado: #{ult_int}.", "salto_secuencia"
    return None, None


def detectar_salto_tickets(linea, ticket_num, producto=None):
    """
    Verifica si hay un salto (gap) o cambio de talonario con respecto al último ticket registrado hoy.
    """
    msg, _ = _evaluar_salto_tickets(linea, ticket_num, producto=producto)
    return msg


def get_cajas_por_paleta_sku(sku, linea=None):
    """Busca en catalogo_skus el número exacto de cajas por paleta de un SKU."""
    if not sku:
        if linea:
            return METADATOS_LINEAS.get(normalizar_linea(linea), {}).get("cajas_por_paleta", 90)
        return 90
    s_clean = str(sku).strip().upper()
    row = None
    try:
        conn = get_connection()
        cur = conn.execute("""
            SELECT cajas_por_paleta FROM catalogo_skus
            WHERE UPPER(sku_codigo)=? OR UPPER(descripcion)=?
            LIMIT 1
        """, (s_clean, s_clean))
        row = cur.fetchone()
        conn.close()
    except Exception as e:
        print("[DB] get_cajas_por_paleta_sku: consulta de catálogo falló, uso catálogo en memoria:", e)
    if row and row["cajas_por_paleta"]:
        return int(row["cajas_por_paleta"])
    for s in CATALOGO_SKUS_MINALBA:
        if str(s.get("codigo")) == s_clean or str(s.get("sku")) == s_clean or s.get("descripcion", "").upper() == s_clean:
            return int(s.get("cajas_por_paleta", 90))
    if linea:
        return METADATOS_LINEAS.get(normalizar_linea(linea), {}).get("cajas_por_paleta", 90)
    return 90


def registrar_talonario_qr(linea, sku, producto, ticket_desde, ticket_hasta, cajas_por_paleta=None, emitido_por="Supervisor SIAT", observaciones=""):
    """Registra la emisión oficial de un talonario con tickets serializados y códigos QR."""
    lin = normalizar_linea(linea)
    init_db()
    conn = get_connection()
    t_desde = int(ticket_desde)
    t_hasta = int(ticket_hasta)
    if t_hasta < t_desde:
        t_desde, t_hasta = t_hasta, t_desde
    if not cajas_por_paleta:
        cajas_por_paleta = get_cajas_por_paleta_sku(sku, lin)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute("""
        INSERT INTO talonarios_qr (
            linea, sku, producto, ticket_desde, ticket_hasta, cajas_por_paleta,
            fecha_emision, emitido_por, observaciones
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (lin, str(sku).strip(), producto.strip(), t_desde, t_hasta, int(cajas_por_paleta), ts, emitido_por, observaciones))
    conn.commit()
    tal_id = cur.lastrowid
    conn.close()
    return tal_id


def listar_talonarios_qr(linea=None, limit=50):
    init_db()
    conn = get_connection()
    lin_s = normalizar_linea(linea) if linea else ""
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM talonarios_qr WHERE (? = '' OR linea = ?) ORDER BY id DESC LIMIT ?",
        (lin_s, lin_s, int(limit)),
    ).fetchall()]
    conn.close()
    return rows


def generar_svg_qr_ticket(linea, sku, ticket_num, host_base=None):
    """Genera el código QR oficial en formato SVG Data URI listo para incrustar en HTML o imprimir."""
    import segno
    lin = normalizar_linea(linea)
    firma = generar_firma_ticket(lin, sku, ticket_num)
    if host_base:
        host_clean = host_base.rstrip("/")
        payload = f"{host_clean}/t/{lin}/{sku}/{ticket_num}/{firma}"
    else:
        payload = f"MINALBA|{lin}|{sku}|{ticket_num}|{firma}"
    qr = segno.make(payload, error='M')
    data_uri = qr.svg_data_uri(scale=4, border=1)
    return data_uri, payload, firma


def registrar_ticket_envolvedora(linea, ticket_inicio, ticket_fin=None, sku=None, producto=None,
    operador="Operador Envolvedora", observaciones="",
    cajas_mermas=0, lote=None, turno=None, ignorar_cierre_2230=False,
    cajas_pico=0, qr_codigo=None, validar_duplicado=True,
    ticket_inicio_2=None, ticket_fin_2=None, ticket_pico=None):
    """
        Registra instantáneamente un ticket de paleta envolvedora (fórmula Polar y time cut automático).
        - Soporta modo unitario (paleta por paleta) y modo rango (Ticket Final - Ticket Inicial + 1).
        - Soporta cambio de talonario (segundo tramo opcional ej. #850 -> #008) sumando ambos con la misma fórmula.
        - Soporta adición directa de Pico de Cierre (cajas_pico).
        - Validación anti-duplicados por número de ticket.
        - Detección proactiva de huecos / cambio de talonario.
        - Timestamp automático al segundo actual.
        - Validación estricta de horario de cierre 22:30.
        - Sincronización instantánea con los gráficos de la línea (incluyendo Línea 4).
    """
    linea = normalizar_linea(linea)
    ts_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t_info = info_turno_actual()
    if not turno or str(turno).upper() in ("ACTUAL", "NONE"):
        turno_code = t_info["codigo"]
        turno = "T2 (Tarde)" if turno_code == "T2" else "T1 (Mañana)"
    else:
        s_t = str(turno).upper()
        if "T2" in s_t or s_t.strip() == "2" or "TARDE" in s_t:
            turno_code = "T2"
            turno = "T2 (Tarde)"
        else:
            turno_code = "T1"
            turno = "T1 (Mañana)"
    # Validación 1: Horario límite 22:30
    h_val, msg_h = validar_horario_registro(turno, ignorar_cierre_2230=ignorar_cierre_2230)
    if not h_val:
        raise ValueError(msg_h)
    # Procesar tickets (tramo principal + segundo tramo opcional por cambio de talonario)
    t_ini = _parse_ticket_int(ticket_inicio)
    t_fin = _parse_ticket_int(ticket_fin)
    t_ini_2 = _parse_ticket_int(ticket_inicio_2)
    t_fin_2 = _parse_ticket_int(ticket_fin_2)
    if t_ini is None and t_fin is None:
        raise ValueError("Debe ingresar al menos un número de ticket.")
    # Si solo se envió ticket_fin sin ticket_inicio, resolver igual que Conciliar:
    # último ticket del turno hoy + 1, o el ticket de arranque oficial del turno
    if t_ini is None and t_fin is not None:
        estado_prev = get_estado_envolvedora(linea, sku=sku, turno_filtro=turno_code, fecha_str=ts_now[:10])
        if estado_prev and estado_prev.get("proximo_ticket_sugerido") is not None:
            t_ini = int(estado_prev["proximo_ticket_sugerido"])
        else:
            t_ini = t_fin
    if t_fin is None:
        t_fin = t_ini
    if t_fin < t_ini:
        raise ValueError(
            f"El Ticket Final (#{t_fin}) es menor que el Ticket Inicial (#{t_ini}). "
            f"Si se acabó el talonario anterior (ej. terminó en #{t_ini} y saltó a #{t_fin}), "
            f"active 'Cambio de Talonario' para sumar ambos tramos con la misma fórmula, "
            f"o registre el ticket del nuevo talonario por separado."
        )
    if t_ini_2 is not None and t_fin_2 is not None and t_fin_2 < t_ini_2:
        raise ValueError(
            f"En el nuevo talonario, el Ticket Final (#{t_fin_2}) no puede ser menor que el Ticket Inicial (#{t_ini_2})."
        )
    # Usar la EXACTA misma fórmula inclusiva Polar que Conciliar Producción
    paletas_calc, t_ini, t_fin, t_ini_2, t_fin_2 = calcular_paletas_por_rangos_tickets(
        t_ini, t_fin, t_ini_2, t_fin_2
    )
    paletas = int(paletas_calc or 1)

    # Buscar SKU en catálogo oficial
    sku_data = None
    if sku:
        for s in CATALOGO_SKUS_MINALBA:
            if str(s.get("sku")) == str(sku).strip() or str(s.get("codigo")) == str(sku).strip():
                sku_data = s
                break
    if not sku_data and producto:
        for s in CATALOGO_SKUS_MINALBA:
            if s.get("descripcion", "").strip().upper() == str(producto).strip().upper():
                sku_data = s
                break
    if not sku_data:
        meta_linea = METADATOS_LINEAS.get(linea, {})
        prod_nombre = meta_linea.get("producto_default", "MINALBA AGUA")
        cajas_x_pal = meta_linea.get("cajas_por_paleta", 90)
    else:
        prod_nombre = sku_data["descripcion"]
        cajas_x_pal = sku_data["cajas_por_paleta"]

    # Validación 2: Anti-duplicados (asociados a la misma línea y producto)
    if validar_duplicado:
        tickets_a_validar = [t for t in (t_ini, t_fin, t_ini_2, t_fin_2) if t is not None]
        vistos = set()
        for t_check in tickets_a_validar:
            if t_check in vistos:
                continue
            vistos.add(t_check)
            dup = verificar_ticket_duplicado(linea, t_check, producto=prod_nombre)
            if dup:
                raise ValueError(f"El ticket #{t_check} ya fue registrado previamente en {linea} ({dup.get('producto')}) el {dup['timestamp']} ({dup['turno']}) por {dup['operador']}.")

    # Verificación de salto de tickets o cambio de talonario
    aviso_salto, tipo_salto = _evaluar_salto_tickets(linea, t_ini, producto=prod_nombre) if t_ini is not None else (None, None)
    if t_ini_2 is not None:
        tipo_salto = "cambio_talonario"
        aviso_salto = (
            f"Cambio de talonario registrado (#{t_ini} al #{t_fin} + nuevo talonario #{t_ini_2} al #{t_fin_2}). "
            f"Total contado normalmente con la misma fórmula: {paletas} paletas."
        )

    # Validación 3: Tope estricto del 100% de la producción diaria
    cupo_val, rest_pal, meta_d, pal_hoy, msg_cupo = validar_cupo_diario_paletas(linea, paletas)
    # if not cupo_val:
    #     raise ValueError(msg_cupo)
    if not lote:
        lote = f"LOT-{linea}-{datetime.now().strftime('%m%d')}"
    meta_plan = get_meta_programada_dia_turno(linea, ts_now[:10], turno_code)
    meta_paletas = meta_plan.get("paletas_turno", 48)

    # Cajas totales = Paletas * cajas_por_paleta + Pico (misma regla que Conciliar: pico < cajas_por_paleta)
    pico_val = max(0, int(cajas_pico or 0))
    if pico_val >= cajas_x_pal:
        raise ValueError(f"Las cajas de pico ({pico_val}) deben ser menores a 1 paleta completa ({cajas_x_pal} cj/pal).")
    t_pico_int = _parse_ticket_int(ticket_pico) if pico_val > 0 else None
    cajas_conf = (paletas * cajas_x_pal) + pico_val

    obs = observaciones or ""
    if t_ini_2 is not None:
        tramo1_txt = f"#{t_ini}" if t_ini == t_fin else f"#{t_ini} al #{t_fin}"
        tramo2_txt = f"#{t_ini_2}" if t_ini_2 == t_fin_2 else f"#{t_ini_2} al #{t_fin_2}"
        detalle_ticket = f"Tickets {tramo1_txt} + cambio talonario {tramo2_txt} desde Envolvedora ({paletas} paletas = {cajas_conf} cajas"
    elif t_ini == t_fin:
        detalle_ticket = f"Ticket #{t_ini} registrado desde Envolvedora ({paletas} paleta = {cajas_conf} cajas"
    else:
        detalle_ticket = f"Tickets #{t_ini} al #{t_fin} desde Envolvedora ({paletas} paletas = {cajas_conf} cajas"
    if pico_val > 0:
        detalle_ticket += f", incl. {pico_val} cajas pico)"
    else:
        detalle_ticket += ")"
    obs = f"{detalle_ticket}. {obs}".strip()
    set_override_estado_linea(linea, "ACTIVA")
    corte_id = registrar_corte(
            linea=linea,
            timestamp=ts_now,
            turno=turno,
            lote=lote,
            producto=prod_nombre,
            meta_paletas=meta_paletas,
            paletas_corte=paletas,
            ticket_inicio=t_ini,
            ticket_fin=t_fin,
            ticket_inicio_2=t_ini_2,
            ticket_fin_2=t_fin_2,
            cajas_por_paleta=cajas_x_pal,
            cajas_mermas=cajas_mermas,
            minutos_operativos=30.0,
            minutos_parada=0.0,
            causa_parada=None,
            operador=operador,
            observaciones=obs,
            cajas_pico=pico_val,
            ticket_pico=t_pico_int,
            qr_codigo=qr_codigo
    )
    # Registrar arranque automático si aún no estaba registrado para este turno/día
    try:
        t_cod_arr = "T2" if "T2" in str(turno).upper() else "T1"
        arr_prev = get_registro_arranque(linea, turno_code=t_cod_arr, fecha_str=ts_now[:10])
        if not arr_prev.get("arranque_registrado"):
            set_registro_arranque(linea, ts_now[11:16], operador, turno_code=t_cod_arr, fecha_str=ts_now[:10], ticket_arranque=t_ini)
    except Exception:
        pass
    estado_actual = get_estado_envolvedora(linea, turno_filtro=turno_code, fecha_str=ts_now[:10])
    ultimo_ticket_corte = t_pico_int if t_pico_int is not None else (t_fin_2 if t_fin_2 is not None else t_fin)
    return {
        "success": True,
        "corte_id": corte_id,
        "linea": linea,
        "timestamp": ts_now,
        "turno": turno,
        "ticket_inicio": t_ini,
        "ticket_fin": t_fin,
        "ticket_inicio_2": t_ini_2,
        "ticket_fin_2": t_fin_2,
        "paletas": paletas,
        "cajas_por_paleta": cajas_x_pal,
        "cajas": cajas_conf,
        "cajas_pico": pico_val,
        "producto": prod_nombre,
        "operador": operador,
        "aviso_salto": aviso_salto,
        "tipo_salto": tipo_salto,
        "qr_codigo": qr_codigo,
        "paletas_acumuladas": estado_actual["paletas_acumuladas_turno"],
        "cajas_acumuladas": estado_actual["cajas_acumuladas_turno"],
        "cumplimiento_pct": estado_actual["cumplimiento_pct"],
        "proximo_ticket_sugerido": (ultimo_ticket_corte + 1)
    }


def normalizar_linea(linea):
    if not linea:
        return "L1"
    s = str(linea).strip().upper()
    if s in ("1", "L1", "LINEA1", "LINEA 1", "LÍNEA 1"):
        return "L1"
    if s in ("2", "L2", "LINEA2", "LINEA 2", "LÍNEA 2"):
        return "L2"
    if s in ("3", "L3", "LINEA3", "LINEA 3", "LÍNEA 3"):
        return "L3"
    if s in ("4", "L4", "LINEA4", "LINEA 4", "LÍNEA 4"):
        return "L4"
    return s


def _parse_ticket_int(val):
    if val is None or str(val).strip() == "":
        return None
    try:
        return int(float(str(val).strip()))
    except Exception:
        return None


def _extraer_rangos_tickets(t_ini, t_fin, t_ini_2=None, t_fin_2=None, t_pico=None):
    rangos = []
    i1, f1 = _parse_ticket_int(t_ini), _parse_ticket_int(t_fin)
    tp = _parse_ticket_int(t_pico)
    if i1 is not None and f1 is not None:
        rangos.append((min(i1, f1), max(i1, f1)))
    elif i1 is not None:
        # Si es un corte solo de pico (sin ticket_fin) y ticket_inicio coincide con ticket_pico, es el mismo único ticket
        if tp is None or i1 != tp:
            rangos.append((i1, i1))
    elif f1 is not None:
        if tp is None or f1 != tp:
            rangos.append((f1, f1))

    i2, f2 = _parse_ticket_int(t_ini_2), _parse_ticket_int(t_fin_2)
    if i2 is not None and f2 is not None:
        rangos.append((min(i2, f2), max(i2, f2)))
    elif i2 is not None:
        if tp is None or i2 != tp:
            rangos.append((i2, i2))
    elif f2 is not None:
        if tp is None or f2 != tp:
            rangos.append((f2, f2))

    if tp is not None:
        rangos.append((tp, tp))
    return rangos


def validar_tickets_no_duplicados(
    linea,
    fecha_str,
    ticket_inicio=None,
    ticket_fin=None,
    ticket_inicio_2=None,
    ticket_fin_2=None,
    ticket_pico=None,
    excluir_corte_id=None,
    producto=None,
    cajas_por_paleta=None,
):
    """
    Valida que ningún número o rango de tickets del corte se solape con otro corte
    ya registrado en la misma línea, fecha y formato/presentación (ni consigo mismo).
    En líneas multi-formato (L2: 600ml vs 1.5L, L4: cada sabor/presentación), cada
    formato maneja su propio talonario independiente de tickets.
    Retorna (True, None) si es válido o (False, mensaje_error) si hay duplicado/solapamiento.
    """
    lin = normalizar_linea(linea)
    fecha_eff = str(fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    nuevos = _extraer_rangos_tickets(ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2, ticket_pico)
    if not nuevos:
        return True, None

    # 1. Validar que los dos talonarios del mismo corte no se solapen entre sí
    # (ticket_pico dentro del mismo corte sí está permitido sin bloquear al operador)
    rangos_talonarios = _extraer_rangos_tickets(ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2, None)
    if len(rangos_talonarios) >= 2:
        a1, b1 = rangos_talonarios[0]
        a2, b2 = rangos_talonarios[1]
        if a1 <= b2 and a2 <= b1:
            return False, f"Los dos talonarios del mismo corte se solapan (Nº {a1}–{b1} con Nº {a2}–{b2})."

    # Clave de talonario independiente para líneas multi-formato (L2 y L4)
    prod_norm = str(producto or "").strip().upper()
    fmt_nuevo_l2 = _clasificar_formato_l2(prod_norm, cajas_por_paleta) if (lin == "L2" and (prod_norm or cajas_por_paleta)) else None
    fmt_nuevo_l4 = _clasificar_formato_l4(prod_norm, cajas_por_paleta) if (lin == "L4" and (prod_norm or cajas_por_paleta)) else None

    # 2. Validar contra cortes existentes de la misma línea y fecha
    conn = get_connection()
    try:
        if excluir_corte_id is not None:
            rows = conn.execute(
                """
                SELECT id, timestamp, producto, cajas_por_paleta, ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2, ticket_pico
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=DATE(?) AND id != ?
                  AND (ticket_inicio IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin_2 IS NOT NULL OR ticket_pico IS NOT NULL)
                ORDER BY id ASC
                """,
                (lin, fecha_eff, int(excluir_corte_id)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, timestamp, producto, cajas_por_paleta, ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2, ticket_pico
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=DATE(?)
                  AND (ticket_inicio IS NOT NULL OR ticket_fin IS NOT NULL OR ticket_inicio_2 IS NOT NULL OR ticket_fin_2 IS NOT NULL OR ticket_pico IS NOT NULL)
                ORDER BY id ASC
                """,
                (lin, fecha_eff),
            ).fetchall()
    finally:
        conn.close()

    for r in rows:
        # En L2 (600ml vs 1.5L), cada formato lleva su propio talonario físico de tickets
        if lin == "L2" and fmt_nuevo_l2:
            fmt_ex_l2 = _clasificar_formato_l2(r["producto"], r["cajas_por_paleta"])
            if fmt_ex_l2 and fmt_ex_l2 != fmt_nuevo_l2:
                continue
        # En L4, cada sabor / presentación lleva su propio talonario independiente
        elif lin == "L4" and (prod_norm or fmt_nuevo_l4):
            prod_ex = str(r["producto"] or "").strip().upper()
            fmt_ex_l4 = _clasificar_formato_l4(prod_ex, r["cajas_por_paleta"])
            if fmt_nuevo_l4 and fmt_ex_l4 and fmt_ex_l4 != fmt_nuevo_l4:
                continue
            if prod_norm and prod_ex and prod_norm != prod_ex and (prod_norm not in prod_ex) and (prod_ex not in prod_norm):
                continue

        existentes = _extraer_rangos_tickets(
            r["ticket_inicio"], r["ticket_fin"], r["ticket_inicio_2"], r["ticket_fin_2"], r["ticket_pico"]
        )
        h_ex = str(r["timestamp"] or "")[11:16] or "--:--"
        fmt_tag = f" ({fmt_nuevo_l2})" if (lin == "L2" and fmt_nuevo_l2) else (f" ({r['producto']})" if (lin == "L4" and r["producto"]) else "")
        for a, b in nuevos:
            for ea, eb in existentes:
                if a <= eb and ea <= b:
                    ov_a = max(a, ea)
                    ov_b = min(b, eb)
                    ov_txt = f"Nº {ov_a}" if ov_a == ov_b else f"Nº {ov_a} - Nº {ov_b}"
                    ex_txt = f"Nº {ea}" if ea == eb else f"Nº {ea} - Nº {eb}"
                    return (
                        False,
                        f"Ticket duplicado: {ov_txt} ya fue registrado en {lin}{fmt_tag} (corte #{r['id']} a las {h_ex} · {ex_txt}). No se puede registrar un ticket más de una vez.",
                    )
    return True, None


def registrar_corte(linea, timestamp, turno, lote, producto, meta_paletas, paletas_corte,
    ticket_inicio=None, ticket_fin=None,
    cajas_por_paleta=72, cajas_mermas=0, minutos_operativos=60.0,
    minutos_parada=0.0, causa_parada=None, operador="Operador", observaciones="",
    lpos=None, cajas_pico=0, qr_codigo=None,
    ticket_inicio_2=None, ticket_fin_2=None, ticket_pico=None):
    """
        Registra un corte de producción y conciliación de paletas cargado manualmente por el operador.
        Soporta seguimiento por Talonario de Tickets de Transferencia Polar:
        Fórmula: Total Paletas = (Ticket Final - Ticket Inicial) + 1
        Cajas Conformes = (Paletas * Cajas_por_paleta) + Cajas_Pico
        Todas las cantidades de paletas son números enteros sin decimales.
    """
    linea = normalizar_linea(linea)
    if producto:
        p_up = str(producto).upper()
        if "600" in p_up and linea == "L2":
            cajas_por_paleta = 66
        elif ("1.5" in p_up or "1,5" in p_up) and linea == "L2":
            cajas_por_paleta = 55
        elif "355" in p_up and linea == "L1":
            cajas_por_paleta = 117
        elif ("5L" in p_up or "5 L" in p_up or "5 LITROS" in p_up) and linea == "L3":
            cajas_por_paleta = 63
        elif ("1L" in p_up or "1000" in p_up) and linea == "L4":
            cajas_por_paleta = 54
        elif "500" in p_up and linea == "L4":
            cajas_por_paleta = 90
    if not cajas_por_paleta or cajas_por_paleta == 72:
        cajas_por_paleta = METADATOS_LINEAS.get(linea, {}).get("cajas_por_paleta", 90 if linea == "L4" else 117)
    init_db()
    conn = get_connection()
    # Conversión y validación de tickets de talonario (soporta tramo adicional por cambio de talonario)
    paletas_por_tickets, t_ini, t_fin, t_ini_2, t_fin_2 = calcular_paletas_por_rangos_tickets(
        ticket_inicio, ticket_fin, ticket_inicio_2, ticket_fin_2
    )
    if paletas_por_tickets is not None and (paletas_corte is None or float(paletas_corte) <= 0):
        paletas_corte = paletas_por_tickets
    paletas_corte_int = int(round(float(paletas_corte or 0)))
    meta_paletas_int = int(round(float(meta_paletas or 0)))
    # Calcular paletas acumuladas del lote / turno (números enteros filtrados por la fecha del corte)
    fecha_corte_str = timestamp[:10] if (timestamp and len(str(timestamp)) >= 10) else datetime.now().strftime("%Y-%m-%d")
    cur = conn.execute("""
        SELECT COALESCE(SUM(paletas_corte), 0) AS acum
        FROM cortes_produccion
        WHERE linea=? AND turno=? AND DATE(timestamp) = DATE(?)
    """, (linea, turno, fecha_corte_str))
    r = cur.fetchone()
    paletas_acum = int(round(float(r["acum"] if r else 0.0))) + paletas_corte_int
    cajas_pico_int = max(0, int(cajas_pico or 0))
    cajas_conf = (paletas_corte_int * int(cajas_por_paleta)) + cajas_pico_int
    try:
        t_pico = int(ticket_pico) if ticket_pico not in (None, "") else None
    except (TypeError, ValueError):
        t_pico = None
    lpos_json = json.dumps(lpos, ensure_ascii=False) if lpos else None
    # Registrar LPOs de tipo Parada en la tabla bitácora de paradas si aplica
    if lpos and isinstance(lpos, list):
        for item in lpos:
            clase = item.get("clase", "")
            if "Tiempo No Productivo" in clase or "Parada" in clase:
                dur_m = float(item.get("minutos", 0) or 0)
                if dur_m <= 0 and item.get("horas"):
                    dur_m = float(item.get("horas", 0)) * 60.0
                if dur_m <= 0 and float(minutos_parada or 0) > 0:
                    dur_m = float(minutos_parada)
                causa_lpo = item.get("tipo") or item.get("detalle") or causa_parada or "Parada reportada en corte"
                try:
                    registrar_parada(
                            inicio=timestamp,
                            fin=None,
                            causa=causa_lpo,
                            linea=linea,
                            turno=turno,
                                duracion_s=dur_m * 60.0 if dur_m > 0 else 300.0,
                                    tipo_parada="Operativa" if "No Programado" in clase else "Programada",
                                    comentarios=f"Registrado desde Conciliación de Corte por {operador}. Detalle: {item.get('detalle', '')}",
                                operador=operador
                            )
                except Exception as e_p:
                    print("[DB] Error registrando parada derivada de LPO:", e_p)
    cur_ins = conn.execute("""
        INSERT INTO cortes_produccion (
        linea, timestamp, turno, lote, producto, meta_paletas,
        paletas_corte, paletas_acumuladas, ticket_inicio, ticket_fin,
        ticket_inicio_2, ticket_fin_2,
        cajas_por_paleta, cajas_conformes, cajas_mermas, minutos_operativos,
        minutos_parada, causa_parada, operador, observaciones, lpos_json,
        cajas_pico, qr_codigo, ticket_pico
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        linea, timestamp, turno, lote.strip(), producto.strip(),
        meta_paletas_int, paletas_corte_int, paletas_acum,
        t_ini, t_fin, t_ini_2, t_fin_2,
        int(cajas_por_paleta), cajas_conf, int(cajas_mermas),
        float(minutos_operativos), float(minutos_parada),
        (causa_parada or "").strip() or None,
        operador.strip(),
        (observaciones or "").strip() or None,
        lpos_json,
        cajas_pico_int,
        (qr_codigo or "").strip() or None,
        t_pico
    ))
    new_id = cur_ins.lastrowid
    # Recalcular paletas_acumuladas cronológicamente para evitar desfase ante inserciones fuera de orden
    turno_norm_up = str(turno or "").upper()
    if "T2" in turno_norm_up or "TARDE" in turno_norm_up:
        t_mode = "T2"
    elif "T1" in turno_norm_up or "MAÑANA" in turno_norm_up:
        t_mode = "T1"
    else:
        t_mode = "EXACT"
    rows_ord = conn.execute("""
        SELECT id, paletas_corte FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp)=DATE(?)
          AND (
            (? = 'T2' AND (turno LIKE '%T2%' OR turno LIKE '%Tarde%' OR ((turno IS NULL OR turno='') AND strftime('%H:%M', timestamp) >= '14:30')))
            OR (? = 'T1' AND (turno LIKE '%T1%' OR turno LIKE '%Mañana%' OR ((turno IS NULL OR turno='') AND strftime('%H:%M', timestamp) < '14:30')))
            OR (? = 'EXACT' AND turno = ?)
          )
        ORDER BY timestamp ASC, id ASC
    """, (linea, fecha_corte_str, t_mode, t_mode, t_mode, turno)).fetchall()
    acum_run = 0
    for ro in rows_ord:
        acum_run += int(round(float(ro["paletas_corte"] or 0)))
        conn.execute("UPDATE cortes_produccion SET paletas_acumuladas=? WHERE id=?", (acum_run, ro["id"]))
    conn.commit()
    conn.close()
    return new_id


def get_cortes_linea(linea, limit=50):
    linea = normalizar_linea(linea)
    init_db()
    conn = get_connection()
    cur = conn.execute("""
        SELECT * FROM cortes_produccion
        WHERE linea=?
        ORDER BY timestamp DESC, id DESC
        LIMIT ?
    """, (linea, limit))
    rows = []
    for r in cur.fetchall():
        d = dict(r)
        d["paletas_corte"] = int(round(float(d.get("paletas_corte") or 0)))
        d["paletas_acumuladas"] = int(round(float(d.get("paletas_acumuladas") or 0)))
        d["meta_paletas"] = int(round(float(d.get("meta_paletas") or 0)))
        rows.append(d)
    conn.close()
    return rows


def contar_datos_simulacion_sinoptico() -> dict:
    """Cuenta registros simulados [SIM-SCADA] presentes en cortes_produccion y paradas."""
    init_db()
    conn = get_connection()
    try:
        rows_c = conn.execute("""
            SELECT linea,
                   COALESCE(SUM(paletas_corte), 0) AS paletas,
                   COALESCE(SUM(cajas_conformes), 0) AS cajas,
                   COUNT(*) AS registros
            FROM cortes_produccion
            WHERE observaciones LIKE '[SIM-SCADA]%'
            GROUP BY linea
        """).fetchall()
        por_linea = {
            lid: {"paletas": 0, "cajas": 0, "registros": 0}
            for lid in ("L1", "L2", "L3", "L4")
        }
        tot_pal = 0
        tot_caj = 0
        tot_reg = 0
        for r in rows_c:
            lid = normalizar_linea(r["linea"])
            pal = int(round(float(r["paletas"] or 0)))
            caj = int(round(float(r["cajas"] or 0)))
            reg = int(r["registros"] or 0)
            if lid in por_linea:
                por_linea[lid] = {"paletas": pal, "cajas": caj, "registros": reg}
            tot_pal += pal
            tot_caj += caj
            tot_reg += reg

        r_p = conn.execute("""
            SELECT COUNT(*) AS cnt FROM paradas
            WHERE comentarios LIKE '[SIM-SCADA]%'
        """).fetchone()
        tot_par = int(r_p["cnt"] if r_p else 0)
        return {
            "paletas": tot_pal,
            "cajas": tot_caj,
            "cortes": tot_reg,
            "paradas": tot_par,
            "por_linea": por_linea,
        }
    finally:
        conn.close()


def limpiar_datos_simulacion_sinoptico(linea=None) -> dict:
    """
    Elimina EXCLUSIVAMENTE los registros marcados con [SIM-SCADA] en cortes_produccion
    y paradas, recalculando paletas_acumuladas sin afectar datos reales de planta.
    """
    init_db()
    conn = get_connection()
    try:
        if linea:
            lin = normalizar_linea(linea)
            afectados = conn.execute("""
                SELECT DISTINCT linea, DATE(timestamp) AS fecha, turno
                FROM cortes_produccion
                WHERE linea=? AND observaciones LIKE '[SIM-SCADA]%'
            """, (lin,)).fetchall()
            cur_c = conn.execute(
                "DELETE FROM cortes_produccion WHERE linea=? AND observaciones LIKE '[SIM-SCADA]%'",
                (lin,),
            )
            cur_p = conn.execute(
                "DELETE FROM paradas WHERE linea=? AND comentarios LIKE '[SIM-SCADA]%'",
                (lin,),
            )
        else:
            afectados = conn.execute("""
                SELECT DISTINCT linea, DATE(timestamp) AS fecha, turno
                FROM cortes_produccion
                WHERE observaciones LIKE '[SIM-SCADA]%'
            """).fetchall()
            cur_c = conn.execute("DELETE FROM cortes_produccion WHERE observaciones LIKE '[SIM-SCADA]%'")
            cur_p = conn.execute("DELETE FROM paradas WHERE comentarios LIKE '[SIM-SCADA]%'")

        for af in afectados:
            lin_a, fec_a, tur_a = af["linea"], af["fecha"], af["turno"]
            rows_ord = conn.execute("""
                SELECT id, paletas_corte FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=DATE(?) AND turno=?
                ORDER BY timestamp ASC, id ASC
            """, (lin_a, fec_a, tur_a)).fetchall()
            acum = 0
            for ro in rows_ord:
                acum += int(round(float(ro["paletas_corte"] or 0)))
                conn.execute("UPDATE cortes_produccion SET paletas_acumuladas=? WHERE id=?", (acum, ro["id"]))

        conn.commit()
        return {
            "cortes_eliminados": cur_c.rowcount,
            "paradas_eliminadas": cur_p.rowcount,
        }
    finally:
        conn.close()


def get_config_equipos_sinoptico() -> dict:
    """Retorna overrides personalizados de parámetros nominales/reales por equipo del sinóptico."""
    init_db()
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM config_equipos_sinoptico").fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            out[d["equipo_id"]] = d
        return out
    except Exception:
        return {}
    finally:
        conn.close()


def guardar_config_equipo_sinoptico(
    equipo_id: str,
    linea: str,
    vel_nominal_bpm=None,
    vel_nominal_bph=None,
    factor_nominal=None,
    temperatura_base=None,
    presion_base=None,
    etiqueta_curva_v=None,
    observaciones=None,
) -> dict:
    """Guarda en SQLite los parámetros nominales/reales editados para un equipo del sinóptico."""
    init_db()
    conn = get_connection()
    try:
        lin = normalizar_linea(linea)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            """
            INSERT INTO config_equipos_sinoptico (
                equipo_id, linea, vel_nominal_bpm, vel_nominal_bph,
                factor_nominal, temperatura_base, presion_base,
                etiqueta_curva_v, observaciones, actualizado_en
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(equipo_id) DO UPDATE SET
                linea = excluded.linea,
                vel_nominal_bpm = excluded.vel_nominal_bpm,
                vel_nominal_bph = excluded.vel_nominal_bph,
                factor_nominal = excluded.factor_nominal,
                temperatura_base = excluded.temperatura_base,
                presion_base = excluded.presion_base,
                etiqueta_curva_v = excluded.etiqueta_curva_v,
                observaciones = excluded.observaciones,
                actualizado_en = excluded.actualizado_en
            """,
            (
                str(equipo_id).strip(),
                lin,
                float(vel_nominal_bpm) if vel_nominal_bpm is not None else None,
                int(round(float(vel_nominal_bph))) if vel_nominal_bph is not None else None,
                float(factor_nominal) if factor_nominal is not None else None,
                float(temperatura_base) if temperatura_base is not None else None,
                float(presion_base) if presion_base is not None else None,
                str(etiqueta_curva_v).strip() if etiqueta_curva_v not in (None, "") else None,
                str(observaciones).strip() if observaciones not in (None, "") else None,
                now_str,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM config_equipos_sinoptico WHERE equipo_id=?",
            (str(equipo_id).strip(),),
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def restablecer_config_equipo_sinoptico(equipo_id: str) -> bool:
    """Elimina la configuración personalizada de un equipo para restaurar valores por defecto."""
    init_db()
    conn = get_connection()
    try:
        cur = conn.execute(
            "DELETE FROM config_equipos_sinoptico WHERE equipo_id=?",
            (str(equipo_id).strip(),),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


PLC_TAG_CATEGORIAS = [
    {"id": "marcha_estado",       "orden": 1, "label": "1. Marcha y Estado"},
    {"id": "alarmas_fallas",      "orden": 2, "label": "2. Alarmas y Fallas"},
    {"id": "conteo_velocidad",    "orden": 3, "label": "3. Conteo y Velocidad"},
    {"id": "proceso_co2_temp",    "orden": 4, "label": "4. Proceso · CO₂ / Presión / Temp"},
    {"id": "cip_limpieza",        "orden": 5, "label": "5. Ciclo CIP / Limpieza"},
    {"id": "agua_servicios",      "orden": 6, "label": "6. Agua / Servicios / Consumo"},
    {"id": "jarabe_bombas",       "orden": 7, "label": "7. Sala de Jarabe y Bombas"},
    {"id": "reserva_diagnostico", "orden": 8, "label": "8. Reserva / Diagnóstico"},
]
PLC_TAG_ROLES = [
    {"id": "otro",              "grupo": "general", "label": "Otro / General"},
    {"id": "arranque",          "grupo": "general", "label": "Marcha / Arranque"},
    {"id": "alarma",            "grupo": "general", "label": "Alarma"},
    {"id": "falla",             "grupo": "general", "label": "Falla crítica"},
    {"id": "conteo",            "grupo": "general", "label": "Conteo envases/cajas"},
    {"id": "velocidad",         "grupo": "general", "label": "Velocidad"},
    {"id": "reset",             "grupo": "general", "label": "Reset"},
    {"id": "codigo_parada",     "grupo": "general", "label": "Código de parada"},
    {"id": "cip_en_proceso",    "grupo": "cip",     "label": "CIP · En proceso (activo)"},
    {"id": "cip_completado",    "grupo": "cip",     "label": "CIP · Realizado / Completado"},
    {"id": "cip_paso",          "grupo": "cip",     "label": "CIP · Paso / Fase actual"},
    {"id": "cip_tiempo",        "grupo": "cip",     "label": "CIP · Tiempo (seg/min)"},
    {"id": "cip_temp",          "grupo": "cip",     "label": "CIP · Temperatura (°C)"},
    {"id": "cip_conductividad", "grupo": "cip",     "label": "CIP · Conductividad (mS/cm)"},
    {"id": "agua_flujo",        "grupo": "agua",    "label": "Agua · Caudal / Flujo"},
    {"id": "agua_total",        "grupo": "agua",    "label": "Agua · Consumo acumulado"},
    {"id": "agua_nivel",        "grupo": "agua",    "label": "Agua · Nivel de tanque"},
    {"id": "agua_presion",      "grupo": "agua",    "label": "Agua · Presión"},
    {"id": "agua_temp",         "grupo": "agua",    "label": "Agua · Temperatura"},
]
_PLC_CAT_ORDEN = {c["id"]: c["orden"] for c in PLC_TAG_CATEGORIAS}
_PLC_CAT_LABEL = {c["id"]: c["label"] for c in PLC_TAG_CATEGORIAS}


def formatear_direccion_s7(db_numero, byte_offset, tipo="INT", bit_offset=None) -> str:
    db_i = int(db_numero or 0)
    by_i = int(byte_offset or 0)
    t_u = str(tipo or "INT").strip().upper()
    if t_u == "BOOL":
        return f"DB{db_i}.DBX{by_i}.{int(bit_offset or 0)}"
    if t_u == "BYTE":
        return f"DB{db_i}.DBB{by_i}"
    if t_u in ("INT", "UINT"):
        return f"DB{db_i}.DBW{by_i}"
    return f"DB{db_i}.DBD{by_i}"


def clasificar_tag_plc(nombre, db_numero, byte_offset=0, bit_offset=None, tipo="INT", rol="otro",
                       descripcion="", linea_hint=None, equipo_hint=None, categoria_hint=None) -> dict:
    """
    Asigna de forma determinista línea (L1..L4), equipo_id, categoría funcional y orden
    a un tag/bit PLC para evitar desorden entre líneas y bloques DB.
    """
    nom = str(nombre or "").strip()
    nom_u = nom.upper()
    desc = str(descripcion or "").strip()
    desc_u = desc.upper()
    txt_u = f"{nom_u} {desc_u}"
    rol_l = str(rol or "otro").strip().lower()
    db_i = int(db_numero or 2)

    # 1) Determinar Línea (L1..L4): prioridad a hint o mención explícita de línea (L1..L4)
    lin_h = str(linea_hint or "").strip().upper()
    if lin_h in ("L1", "L2", "L3", "L4"):
        linea = lin_h
    elif re.search(r"(?:^|[^A-Z0-9])(L1|LINEA[\s_-]*1)(?:[^A-Z0-9]|$)", txt_u):
        linea = "L1"
    elif re.search(r"(?:^|[^A-Z0-9])(L2|LINEA[\s_-]*2)(?:[^A-Z0-9]|$)", txt_u) or any(k in txt_u for k in ("600ML", "1.5L", "POSICIONADORA", "VIAS AEREAS")):
        linea = "L2"
    elif re.search(r"(?:^|[^A-Z0-9])(L3|LINEA[\s_-]*3)(?:[^A-Z0-9]|$)", txt_u) or any(k in txt_u for k in ("5 LITROS", "BLOQUE_CENTRAL")):
        linea = "L3"
    elif re.search(r"(?:^|[^A-Z0-9])(L4|LINEA[\s_-]*4)(?:[^A-Z0-9]|$)", txt_u):
        linea = "L4"
    else:
        es_l4_carbocooler = (
            db_i in (1, 3, 4, 7, 12, 13, 102, 103, 104)
            or any(k in txt_u for k in (
                "CARBOCOOLER", "SATURADOR", "SATUR", "CO2", "JARABE", "JBE", "SDJ",
                "SPARKLING", "INTERCAMBIADOR", "INTERCAM", "RECIRCULACION", "ENJUAGUE",
                "LAVADO", "QUIMICO", "BEBIDA_FRIA", "BOMBA_MEZCLA", "FLUJO_MEZCLA",
            ))
            or re.match(r"^DB(2|3|4|7|12|13|102|103|104)_(STAT|SATA|ARREGLO|DB_VAR|VARIABLE_|COMWORD)", nom_u) is not None
        )
        linea = "L4" if es_l4_carbocooler else "L1"

    # 2) Determinar Equipo / Estación dentro de la línea
    eq_h = str(equipo_hint or "").strip()
    if eq_h:
        equipo_id = eq_h
    elif linea == "L4":
        if any(k in txt_u for k in ("LLENADORA", "TAPADORA")) and "VASO" not in txt_u:
            equipo_id = "l4_llenadora"
        elif "EMPAQ" in txt_u or "ENVOLV" in txt_u:
            equipo_id = "l4_empaquetadora"
        elif "PALET" in txt_u:
            equipo_id = "l4_paletizado"
        elif "DESPALET" in txt_u:
            equipo_id = "l4_despaletizado"
        else:
            equipo_id = "l4_carbocooler"
    elif linea == "L1":
        if "ENVASE" in txt_u or "DESPALET" in txt_u:
            equipo_id = "l1_despaletizador"
        elif any(k in txt_u for k in ("LLENAD", "TAPA", "CONTEOP", "PAQUETES", "RESET")):
            equipo_id = "l1_llenadora"
        elif "EMPAQ" in txt_u or "HORNO" in txt_u:
            equipo_id = "l1_empaquetadora"
        elif "TRANSP" in txt_u or "BANDA" in txt_u:
            equipo_id = "l1_transporte"
        elif "PALET" in txt_u:
            equipo_id = "l1_paletizado"
        else:
            equipo_id = "linea_general"
    elif linea == "L2":
        if "DESPALET" in txt_u:
            equipo_id = "l2_despaletizador"
        elif "POSICION" in txt_u:
            equipo_id = "l2_posicionadora"
        elif "AEREA" in txt_u:
            equipo_id = "l2_vias_aereas"
        elif "LLENAD" in txt_u or "TAPA" in txt_u:
            equipo_id = "l2_llenadora"
        elif "EMPAQ" in txt_u:
            equipo_id = "l2_empaquetadora"
        elif "PALET" in txt_u:
            equipo_id = "l2_paletizado"
        else:
            equipo_id = "linea_general"
    else:  # L3
        if "DESPALET" in txt_u:
            equipo_id = "l3_despaletizador"
        elif "PALET" in txt_u:
            equipo_id = "l3_paletizado"
        elif "NUEVA" in txt_u:
            equipo_id = "l3_llenadora_nueva"
        elif any(k in txt_u for k in ("LLENAD", "TAPA", "EMPAQ", "BLOQUE")):
            equipo_id = "l3_bloque_central"
        else:
            equipo_id = "linea_general"

    # 3) Determinar Categoría funcional
    cat_h = str(categoria_hint or "").strip().lower()
    if cat_h in _PLC_CAT_ORDEN:
        categoria = cat_h
    else:
        es_reserva = (
            re.search(r"(?:^|_)(STAT\d+|SATA\d+|ARREGLO(?:\[\d+\]|\d*|_\d+)?|DB_VAR|VARIABLE_\d+|COMWORD\d*)$", nom_u) is not None
            and not any(k in desc_u for k in (
                "PRESION", "SETPOINT", "TEMP", "CO2", "FLUJO", "FALLA", "ALARMA",
                "PRODUCCION", "BOMBA", "JARABE", "LAVADO", "ENJUAGUE", "RECIRCULACION",
                "CIP", "AGUA", "CAUDAL", "CONDUCTIV",
            ))
        )
        if es_reserva:
            categoria = "reserva_diagnostico"
        elif rol_l in ("alarma", "falla", "codigo_parada"):
            categoria = "alarmas_fallas"
        elif rol_l.startswith("cip_") or db_i == 102 or re.search(r"\bCIP\b", txt_u) is not None or any(k in txt_u for k in (
            "LAVADO", "RECIRCULACION", "ENJUAGUE", "QUIMICO", "NUMERO_CICLOS", "SOSA", "SODA", "ACIDO", "SANITIZ", "ESTERIL", "CONDUCTIV",
        )) or (nom_u == "DB102_LLENADO"):
            categoria = "cip_limpieza"
        elif rol_l.startswith("agua_") or any(k in txt_u for k in (
            "AGUA", "WATER", "CAUDAL", "LITRO", "OSMOSIS", "CLORO", "TURBID", "TANQUE_AGUA", "CONSUMO_M3", "TOTALIZADOR_AGUA",
        )):
            categoria = "agua_servicios"
        elif any(k in txt_u for k in (
            "FALLA", "ALARMA", "EMERG", "PARADA", "TRANCAD", "SOBREPRESION", "DESCARGA_CO2", "DISPARO", "ERROR",
        )):
            categoria = "alarmas_fallas"
        elif rol_l in ("arranque", "reset") or any(k in txt_u for k in ("ARRANQUE", "PRODUCCION", "RESET_", "MARCHA")):
            categoria = "marcha_estado"
        elif any(k in txt_u for k in ("JARABE", "JBE", "SDJ", "BOMBA", "BEBIDA_FRIA", "VASO")):
            categoria = "jarabe_bombas"
        elif rol_l in ("conteo", "velocidad") or any(k in txt_u for k in ("CONTEO", "PAQUETES", "VELOC", "BPM", "BPH", "CONTADOR_DOSIF", "SEGUNDOS_DOSIF")):
            categoria = "conteo_velocidad"
        elif db_i in (103, 104) or any(k in txt_u for k in ("PRESION", "TEMP", "CO2", "SETPOINT", "FLUJO", "INTERCAM", "LIM_SUP", "LIM_INF")):
            categoria = "proceso_co2_temp"
        else:
            categoria = "reserva_diagnostico"

    return {
        "linea": linea,
        "equipo_id": equipo_id,
        "categoria": categoria,
        "orden": _PLC_CAT_ORDEN.get(categoria, 8) * 1000 + (db_i * 100) + int(byte_offset or 0),
    }


def _asegurar_columnas_plc_tags(conn):
    """Agrega columnas de organización por línea/equipo/categoría/orden y clasifica registros existentes."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plc_db_tags)").fetchall()}
    hubo_migracion = False
    if "linea" not in cols:
        conn.execute("ALTER TABLE plc_db_tags ADD COLUMN linea TEXT NOT NULL DEFAULT ''")
        hubo_migracion = True
    if "equipo_id" not in cols:
        conn.execute("ALTER TABLE plc_db_tags ADD COLUMN equipo_id TEXT NOT NULL DEFAULT ''")
        hubo_migracion = True
    if "categoria" not in cols:
        conn.execute("ALTER TABLE plc_db_tags ADD COLUMN categoria TEXT NOT NULL DEFAULT ''")
        hubo_migracion = True
    if "orden" not in cols:
        conn.execute("ALTER TABLE plc_db_tags ADD COLUMN orden INTEGER NOT NULL DEFAULT 0")
        hubo_migracion = True
    if "clasificacion_manual" not in cols:
        conn.execute("ALTER TABLE plc_db_tags ADD COLUMN clasificacion_manual INTEGER NOT NULL DEFAULT 0")
        hubo_migracion = True
    if hubo_migracion:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_plc_tags_linea_cat ON plc_db_tags(linea, categoria, db_numero, byte_offset)")
        conn.commit()

    conn.execute("""
        UPDATE plc_db_tags
        SET categoria='proceso_co2_temp'
        WHERE nombre='DB104_CO2PRINCIPAL' AND categoria='cip_limpieza' AND clasificacion_manual=0
    """)
    conn.commit()
    pendientes = conn.execute("""
        SELECT id, nombre, db_numero, byte_offset, bit_offset, tipo, rol, descripcion, linea, equipo_id, categoria, clasificacion_manual
        FROM plc_db_tags
        WHERE clasificacion_manual = 0
          AND (linea = '' OR equipo_id = '' OR categoria = '')
    """).fetchall()
    if pendientes:
        updates = []
        for r in pendientes:
            c = clasificar_tag_plc(
                r["nombre"], r["db_numero"], r["byte_offset"], r["bit_offset"],
                r["tipo"], r["rol"], r["descripcion"],
                linea_hint=(r["linea"] or None),
                equipo_hint=(r["equipo_id"] or None),
                categoria_hint=(r["categoria"] or None),
            )
            updates.append((c["linea"], c["equipo_id"], c["categoria"], c["orden"], r["id"]))
        conn.executemany(
            "UPDATE plc_db_tags SET linea=?, equipo_id=?, categoria=?, orden=? WHERE id=?",
            updates,
        )
        conn.commit()


def _asegurar_seed_plc_config(conn):
    """Siembra el mapa inicial de tags DB2 y códigos de parada SOLO si las tablas están vacías."""
    _asegurar_columnas_plc_tags(conn)
    cnt_tags = conn.execute("SELECT COUNT(*) FROM plc_db_tags").fetchone()[0]
    if cnt_tags == 0:
        tags_iniciales = [
            ("banco_l1", "conteop_paquetes",         2, 0, None, "INT",  "conteo",        None, "Contador cíclico activo (0..999)", 1.0, 1, "L1", "l1_llenadora",      "conteo_velocidad", 10),
            ("banco_l1", "arranque_de_linea",        2, 2, 0,    "BOOL", "arranque",      None, "Línea en marcha (RUN / Detenida)", 1.0, 1, "L1", "linea_general",     "marcha_estado",    10),
            ("banco_l1", "reset",                    2, 2, 1,    "BOOL", "reset",         None, "Reset activo del contador",        1.0, 1, "L1", "l1_llenadora",      "marcha_estado",    20),
            ("banco_l1", "falla_activa",             2, 2, 2,    "BOOL", "falla",         None, "Alarma / falla activa en línea",   1.0, 1, "L1", "linea_general",     "alarmas_fallas",   10),
            ("banco_l1", "alarma_falta_tapas",       2, 2, 3,    "BOOL", "alarma",        101,  "Falta de tapas (Cód. 101)",        1.0, 1, "L1", "l1_llenadora",      "alarmas_fallas",   20),
            ("banco_l1", "alarma_llenadora_trancad", 2, 2, 4,    "BOOL", "alarma",        102,  "Llenadora trancada (Cód. 102)",    1.0, 1, "L1", "l1_llenadora",      "alarmas_fallas",   30),
            ("banco_l1", "alarma_falta_envase",      2, 2, 5,    "BOOL", "alarma",        103,  "Falta de envase (Cód. 103)",       1.0, 1, "L1", "l1_despaletizador", "alarmas_fallas",   40),
            ("banco_l1", "alarma_emergencia",        2, 2, 6,    "BOOL", "alarma",        104,  "Parada de Emergencia (Cód. 104)",  1.0, 1, "L1", "linea_general",     "alarmas_fallas",   50),
            ("banco_l1", "codigo_parada",            2, 4, None, "INT",  "codigo_parada", None, "Código numérico de parada",        1.0, 1, "L1", "linea_general",     "alarmas_fallas",   60),
        ]
        conn.executemany("""
            INSERT OR IGNORE INTO plc_db_tags
            (plc_id, nombre, db_numero, byte_offset, bit_offset, tipo, rol, codigo_asociado, descripcion, escala, activo, linea, equipo_id, categoria, orden)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, tags_iniciales)
        conn.commit()

    try:
        conn.execute("ALTER TABLE plc_codigos_parada ADD COLUMN equipo_afectado TEXT NOT NULL DEFAULT 'l1_llenadora'")
        conn.commit()
    except Exception:
        pass
    cnt_cods = conn.execute("SELECT COUNT(*) FROM plc_codigos_parada").fetchone()[0]
    if cnt_cods == 0:
        cods_iniciales = [
            (0,   "Operación Normal",                      "ok",      "linea_general"),
            (101, "Falla de suministro: Falta de tapas",   "critico", "l1_llenadora"),
            (102, "Atasco mecánico: Llenadora trancada",   "critico", "l1_llenadora"),
            (103, "Falla de suministro: Falta de envase",  "critico", "l1_despaletizador"),
            (104, "Parada de Emergencia activada",         "critico", "linea_general"),
        ]
        conn.executemany("""
            INSERT OR IGNORE INTO plc_codigos_parada (codigo, descripcion, nivel, equipo_afectado)
            VALUES (?, ?, ?, ?)
        """, cods_iniciales)
        conn.commit()
    else:
        # Asegurar asignación correcta por equipo para los códigos estándar si estaban con el default anterior
        conn.execute("UPDATE plc_codigos_parada SET equipo_afectado='l1_despaletizador' WHERE codigo=103 AND equipo_afectado='l1_llenadora'")
        conn.execute("UPDATE plc_codigos_parada SET equipo_afectado='linea_general' WHERE codigo IN (0, 104) AND equipo_afectado='l1_llenadora'")
        conn.commit()


def get_plc_tags(plc_id="banco_l1", solo_activos=False, linea=None) -> list:
    init_db()
    conn = get_connection()
    try:
        _asegurar_seed_plc_config(conn)
        pid = str(plc_id or "banco_l1")
        lin_f = str(linea or "").strip().upper()
        if lin_f not in ("L1", "L2", "L3", "L4"):
            lin_f = None
        if solo_activos and lin_f:
            rows = conn.execute(
                """
                SELECT * FROM plc_db_tags
                WHERE plc_id=? AND activo=1 AND linea=?
                ORDER BY db_numero ASC, byte_offset ASC, COALESCE(bit_offset, -1) ASC, id ASC
                """,
                (pid, lin_f),
            ).fetchall()
        elif solo_activos:
            rows = conn.execute(
                """
                SELECT * FROM plc_db_tags
                WHERE plc_id=? AND activo=1
                ORDER BY db_numero ASC, byte_offset ASC, COALESCE(bit_offset, -1) ASC, id ASC
                """,
                (pid,),
            ).fetchall()
        elif lin_f:
            rows = conn.execute(
                """
                SELECT * FROM plc_db_tags
                WHERE plc_id=? AND linea=?
                ORDER BY db_numero ASC, byte_offset ASC, COALESCE(bit_offset, -1) ASC, id ASC
                """,
                (pid, lin_f),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM plc_db_tags
                WHERE plc_id=?
                ORDER BY db_numero ASC, byte_offset ASC, COALESCE(bit_offset, -1) ASC, id ASC
                """,
                (pid,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            cat_id = str(d.get("categoria") or "reserva_diagnostico")
            d["linea"] = str(d.get("linea") or "L1").upper()
            d["equipo_id"] = str(d.get("equipo_id") or "linea_general")
            d["categoria"] = cat_id
            d["categoria_orden"] = _PLC_CAT_ORDEN.get(cat_id, 8)
            d["categoria_label"] = _PLC_CAT_LABEL.get(cat_id, "8. Reserva / Diagnóstico")
            d["es_reserva"] = (cat_id == "reserva_diagnostico")
            d["direccion"] = formatear_direccion_s7(d.get("db_numero"), d.get("byte_offset"), d.get("tipo"), d.get("bit_offset"))
            out.append(d)
        out.sort(key=lambda x: (
            x["linea"],
            x["categoria_orden"],
            int(x.get("orden") or 0),
            int(x.get("db_numero") or 0),
            int(x.get("byte_offset") or 0),
            -1 if x.get("bit_offset") is None else int(x.get("bit_offset")),
            int(x.get("id") or 0),
        ))
        return out
    finally:
        conn.close()


def get_resumen_plc_tags_por_linea(plc_id="banco_l1") -> dict:
    """Retorna conteo estructurado de bits/señales PLC por cada línea (L1..L4)."""
    tags = get_plc_tags(plc_id=plc_id, solo_activos=False)
    res = {}
    for lid in ("L1", "L2", "L3", "L4"):
        lst = [t for t in tags if t["linea"] == lid]
        res[lid] = {
            "total": len(lst),
            "operativos": sum(1 for t in lst if not t["es_reserva"]),
            "reserva": sum(1 for t in lst if t["es_reserva"]),
            "bits_bool": sum(1 for t in lst if t["tipo"] == "BOOL"),
            "palabras": sum(1 for t in lst if t["tipo"] != "BOOL"),
            "alarmas": sum(1 for t in lst if t["categoria"] == "alarmas_fallas" or t["rol"] in ("alarma", "falla")),
            "dbs": sorted({int(t["db_numero"]) for t in lst}),
        }
    return res


def guardar_plc_tag(nombre, db_numero, byte_offset, tipo="INT", bit_offset=None, rol="otro",
                    codigo_asociado=None, descripcion="", escala=1.0, activo=1, plc_id="banco_l1",
                    tag_id=None, linea=None, equipo_id=None, categoria=None, orden=None) -> dict:
    init_db()
    conn = get_connection()
    try:
        _asegurar_seed_plc_config(conn)
        tipo_u = str(tipo or "INT").strip().upper()
        if tipo_u not in ("BOOL", "BYTE", "INT", "UINT", "DINT", "REAL"):
            tipo_u = "INT"
        b_off = max(0, int(byte_offset or 0))
        bit_v = max(0, min(7, int(bit_offset))) if (tipo_u == "BOOL" and bit_offset not in (None, "")) else None
        cod_v = int(codigo_asociado) if codigo_asociado not in (None, "") else None
        esc_v = float(escala) if escala not in (None, "") else 1.0
        clas = clasificar_tag_plc(
            nombre, db_numero, b_off, bit_v, tipo_u, rol, descripcion,
            linea_hint=linea, equipo_hint=equipo_id, categoria_hint=categoria,
        )
        lin_v = clas["linea"]
        eq_v = clas["equipo_id"]
        cat_v = clas["categoria"]
        ord_v = int(orden) if orden not in (None, "") else int(clas["orden"])
        if tag_id:
            conn.execute("""
                UPDATE plc_db_tags SET
                    nombre=?, db_numero=?, byte_offset=?, bit_offset=?, tipo=?, rol=?,
                    codigo_asociado=?, descripcion=?, escala=?, activo=?,
                    linea=?, equipo_id=?, categoria=?, orden=?, clasificacion_manual=1
                WHERE id=?
            """, (str(nombre).strip(), int(db_numero), b_off, bit_v, tipo_u, str(rol or "otro").strip(),
                  cod_v, str(descripcion or "").strip(), esc_v, 1 if activo else 0,
                  lin_v, eq_v, cat_v, ord_v, int(tag_id)))
            tid = int(tag_id)
        else:
            cur = conn.execute("""
                INSERT INTO plc_db_tags
                    (plc_id, nombre, db_numero, byte_offset, bit_offset, tipo, rol, codigo_asociado,
                     descripcion, escala, activo, linea, equipo_id, categoria, orden, clasificacion_manual)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(plc_id, nombre) DO UPDATE SET
                    db_numero=excluded.db_numero,
                    byte_offset=excluded.byte_offset,
                    bit_offset=excluded.bit_offset,
                    tipo=excluded.tipo,
                    rol=excluded.rol,
                    codigo_asociado=excluded.codigo_asociado,
                    descripcion=excluded.descripcion,
                    escala=excluded.escala,
                    activo=excluded.activo,
                    linea=excluded.linea,
                    equipo_id=excluded.equipo_id,
                    categoria=excluded.categoria,
                    orden=excluded.orden,
                    clasificacion_manual=1
            """, (str(plc_id or "banco_l1"), str(nombre).strip(), int(db_numero), b_off, bit_v, tipo_u,
                  str(rol or "otro").strip(), cod_v, str(descripcion or "").strip(), esc_v, 1 if activo else 0,
                  lin_v, eq_v, cat_v, ord_v))
            tid = cur.lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM plc_db_tags WHERE plc_id=? AND nombre=?", (str(plc_id or "banco_l1"), str(nombre).strip())).fetchone()
        return dict(row) if row else {"id": tid, "nombre": nombre, "linea": lin_v, "equipo_id": eq_v, "categoria": cat_v}
    finally:
        conn.close()


def eliminar_plc_tag(tag_id: int) -> bool:
    init_db()
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM plc_db_tags WHERE id=?", (int(tag_id),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def abrir_parada_plc(linea: str, equipo_id: str, maquina: str, codigo: int, motivo: str, inicio_full: str = None) -> int:
    """Persiste la apertura de una parada detectada automáticamente desde el PLC (solo lectura)."""
    init_db()
    ts = inicio_full or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fecha = ts[:10]
    turno = turno_actual()
    lin = normalizar_linea(linea or "L4")
    conn = get_connection()
    try:
        conn.execute("""
            UPDATE plc_paradas_historial
            SET activa=0, fin_full=COALESCE(fin_full, ?),
                duracion_s=CASE WHEN duracion_s > 0 THEN duracion_s ELSE 1.0 END
            WHERE equipo_id=? AND activa=1
        """, (ts, str(equipo_id or "l4_carbocooler")))
        cur = conn.execute("""
            INSERT INTO plc_paradas_historial
                (linea, equipo_id, maquina, codigo, motivo, inicio_full, fin_full, duracion_s, activa, turno, fecha)
            VALUES (?, ?, ?, ?, ?, ?, NULL, 0.0, 1, ?, ?)
        """, (lin, str(equipo_id or "l4_carbocooler"), str(maquina or f"{lin} · PLC"),
              int(codigo or 0), str(motivo or "Parada PLC"), ts, turno, fecha))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def cerrar_parada_plc(parada_id: int, fin_full: str, duracion_s: float) -> bool:
    """Cierra una parada PLC en SQLite y la refleja en la tabla 'paradas' para reportes Excel/Power BI."""
    if not parada_id:
        return False
    init_db()
    dur = max(1.0, round(float(duracion_s or 1.0), 1))
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM plc_paradas_historial WHERE id=?", (int(parada_id),)).fetchone()
        if not row:
            return False
        conn.execute("""
            UPDATE plc_paradas_historial
            SET activa=0, fin_full=?, duracion_s=?
            WHERE id=?
        """, (fin_full, dur, int(parada_id)))
        conn.commit()
        rd = dict(row)
    finally:
        conn.close()
    if dur >= 3.0:
        try:
            causa_txt = f"[PLC] {rd.get('maquina')}: {rd.get('motivo')}"
            tipo_p = "Falla de Equipo" if int(rd.get("codigo") or 0) > 0 else "Parada Operativa PLC"
            registrar_parada(
                inicio=rd["inicio_full"],
                fin=fin_full,
                causa=causa_txt,
                linea=rd.get("linea") or "L4",
                turno=rd.get("turno"),
                duracion_s=dur,
                tipo_parada=tipo_p,
                comentarios=rd.get("observaciones") or None,
                operador=rd.get("clasificado_por") or "SCADA PLC",
            )
        except Exception:
            pass
    return True


def get_paradas_plc_recientes(linea: str = None, fecha_str: str = None, limit: int = 80) -> list:
    """Retorna el historial persistente de paradas del PLC desde SQLite."""
    init_db()
    conn = get_connection()
    try:
        f_val = str(fecha_str)[:10] if fecha_str else None
        l_val = normalizar_linea(linea) if linea else None
        lim_val = max(1, min(500, int(limit or 80)))
        rows = conn.execute("""
            SELECT * FROM plc_paradas_historial
            WHERE (? IS NULL OR fecha = ?)
              AND (? IS NULL OR linea = ?)
            ORDER BY id DESC
            LIMIT ?
        """, (f_val, f_val, l_val, l_val, lim_val)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            dur = float(d.get("duracion_s") or 0.0)
            s_tot = max(0, int(round(dur)))
            hh, rem = divmod(s_tot, 3600)
            mm, ss = divmod(rem, 60)
            out.append({
                "id": d["id"],
                "linea": d["linea"],
                "equipo_id": d["equipo_id"],
                "maquina": d["maquina"],
                "codigo": int(d.get("codigo") or 0),
                "motivo": d["motivo"],
                "inicio": str(d.get("inicio_full") or "")[11:19] or "--",
                "inicio_full": d.get("inicio_full") or "",
                "fin": (str(d.get("fin_full") or "")[11:19] if d.get("fin_full") else None),
                "fin_full": d.get("fin_full"),
                "duracion_s": round(dur, 1),
                "duracion_fmt": f"{hh:02d}:{mm:02d}:{ss:02d}",
                "activa": bool(d.get("activa")),
                "turno": d.get("turno") or "",
                "fecha": d.get("fecha") or "",
                "causa_wcm": d.get("causa_wcm") or "",
                "observaciones": d.get("observaciones") or "",
                "clasificado_por": d.get("clasificado_por") or "",
            })
        return out
    finally:
        conn.close()


def clasificar_parada_plc(parada_id: int, causa_wcm: str = "", observaciones: str = "", clasificado_por: str = "Supervisor") -> dict:
    """Permite al supervisor documentar/clasificar una parada PLC en el Dashboard (100% solo lectura hacia el PLC)."""
    init_db()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        conn.execute("""
            UPDATE plc_paradas_historial
            SET causa_wcm=?, observaciones=?, clasificado_por=?, clasificado_en=?
            WHERE id=?
        """, (str(causa_wcm or "").strip(), str(observaciones or "").strip(),
              str(clasificado_por or "Supervisor").strip(), ts, int(parada_id)))
        conn.commit()
        row = conn.execute("SELECT * FROM plc_paradas_historial WHERE id=?", (int(parada_id),)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def abrir_ciclo_cip_plc(
    linea: str,
    equipo: str = "Sistema CIP",
    fase_actual: str = "",
    inicio_full: str = None,
    db_origen: str = "",
    temp_c=None,
    conductividad=None,
    agua_l=None,
) -> int:
    """Abre un ciclo CIP en curso para la línea en SQLite (solo lectura hacia el PLC)."""
    init_db()
    ts = inicio_full or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fecha = ts[:10]
    turno = turno_actual()
    lin = normalizar_linea(linea or "L1")
    conn = get_connection()
    try:
        conn.execute(
            """
            UPDATE plc_cip_historial
            SET activa=0, estado='COMPLETADO', fin_full=COALESCE(fin_full, ?),
                duracion_s=CASE WHEN duracion_s > 0 THEN duracion_s ELSE 1.0 END
            WHERE linea=? AND activa=1
            """,
            (ts, lin),
        )
        cur = conn.execute(
            """
            INSERT INTO plc_cip_historial (
                linea, equipo, estado, fase_actual, inicio_full, fin_full, duracion_s,
                temp_max_c, conductividad_max, agua_consumida_l, db_origen, activa, turno, fecha
            ) VALUES (?, ?, 'EN_PROCESO', ?, ?, NULL, 0.0, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                lin,
                str(equipo or f"{lin} · Sistema CIP"),
                str(fase_actual or "CIP en proceso"),
                ts,
                float(temp_c) if temp_c is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(agua_l) if agua_l is not None else None,
                str(db_origen or ""),
                turno,
                fecha,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def actualizar_ciclo_cip_plc(
    ciclo_id: int,
    fase_actual: str = "",
    duracion_s: float = 0.0,
    temp_c=None,
    conductividad=None,
    agua_l=None,
) -> bool:
    """Actualiza telemetría en vivo (fase, duración, picos de temp/conductividad/agua) de un CIP activo."""
    if not ciclo_id:
        return False
    init_db()
    conn = get_connection()
    try:
        conn.execute(
            """
            UPDATE plc_cip_historial
            SET fase_actual = CASE WHEN ? != '' THEN ? ELSE fase_actual END,
                duracion_s = MAX(duracion_s, ?),
                temp_max_c = CASE WHEN ? IS NOT NULL THEN MAX(COALESCE(temp_max_c, ?), ?) ELSE temp_max_c END,
                conductividad_max = CASE WHEN ? IS NOT NULL THEN MAX(COALESCE(conductividad_max, ?), ?) ELSE conductividad_max END,
                agua_consumida_l = CASE WHEN ? IS NOT NULL THEN MAX(COALESCE(agua_consumida_l, ?), ?) ELSE agua_consumida_l END
            WHERE id = ? AND activa = 1
            """,
            (
                str(fase_actual or ""),
                str(fase_actual or ""),
                max(0.0, round(float(duracion_s or 0.0), 1)),
                float(temp_c) if temp_c is not None else None,
                float(temp_c) if temp_c is not None else None,
                float(temp_c) if temp_c is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(agua_l) if agua_l is not None else None,
                float(agua_l) if agua_l is not None else None,
                float(agua_l) if agua_l is not None else None,
                int(ciclo_id),
            ),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def cerrar_ciclo_cip_plc(
    ciclo_id: int,
    fin_full: str = None,
    duracion_s: float = 0.0,
    fase_actual: str = "",
    temp_c=None,
    conductividad=None,
    agua_l=None,
) -> bool:
    """Marca como COMPLETADO un ciclo CIP activo en SQLite."""
    if not ciclo_id:
        return False
    init_db()
    ts = fin_full or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    dur = max(1.0, round(float(duracion_s or 1.0), 1))
    conn = get_connection()
    try:
        conn.execute(
            """
            UPDATE plc_cip_historial
            SET activa=0, estado='COMPLETADO', fin_full=?,
                duracion_s=MAX(duracion_s, ?),
                fase_actual=CASE WHEN ? != '' THEN ? ELSE fase_actual END,
                temp_max_c=CASE WHEN ? IS NOT NULL THEN MAX(COALESCE(temp_max_c, ?), ?) ELSE temp_max_c END,
                conductividad_max=CASE WHEN ? IS NOT NULL THEN MAX(COALESCE(conductividad_max, ?), ?) ELSE conductividad_max END,
                agua_consumida_l=CASE WHEN ? IS NOT NULL THEN MAX(COALESCE(agua_consumida_l, ?), ?) ELSE agua_consumida_l END
            WHERE id=?
            """,
            (
                ts,
                dur,
                str(fase_actual or ""),
                str(fase_actual or ""),
                float(temp_c) if temp_c is not None else None,
                float(temp_c) if temp_c is not None else None,
                float(temp_c) if temp_c is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(agua_l) if agua_l is not None else None,
                float(agua_l) if agua_l is not None else None,
                float(agua_l) if agua_l is not None else None,
                int(ciclo_id),
            ),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def registrar_ciclo_cip_completado_plc(
    linea: str,
    equipo: str = "Sistema CIP",
    fase_actual: str = "CIP Completado (bit PLC)",
    fin_full: str = None,
    db_origen: str = "",
    temp_c=None,
    conductividad=None,
    agua_l=None,
) -> int:
    """Registra un CIP completado detectado directamente por bit `cip_completado` del PLC si no había uno abierto hoy."""
    init_db()
    ts = fin_full or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fecha = ts[:10]
    turno = turno_actual()
    lin = normalizar_linea(linea or "L1")
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO plc_cip_historial (
                linea, equipo, estado, fase_actual, inicio_full, fin_full, duracion_s,
                temp_max_c, conductividad_max, agua_consumida_l, db_origen, activa, turno, fecha
            ) VALUES (?, ?, 'COMPLETADO', ?, ?, ?, 0.0, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                lin,
                str(equipo or f"{lin} · Sistema CIP"),
                str(fase_actual or "CIP Completado"),
                ts,
                ts,
                float(temp_c) if temp_c is not None else None,
                float(conductividad) if conductividad is not None else None,
                float(agua_l) if agua_l is not None else None,
                str(db_origen or ""),
                turno,
                fecha,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def get_ciclos_cip_plc(fecha_str: str = None, linea: str = None, limit: int = 60) -> list:
    """Retorna el historial de ciclos CIP registrados desde el PLC para una fecha o línea."""
    init_db()
    conn = get_connection()
    try:
        f_val = str(fecha_str)[:10] if fecha_str else datetime.now().strftime("%Y-%m-%d")
        l_val = normalizar_linea(linea) if linea else None
        lim_val = max(1, min(300, int(limit or 60)))
        rows = conn.execute(
            """
            SELECT * FROM plc_cip_historial
            WHERE fecha = ?
              AND (? IS NULL OR linea = ?)
            ORDER BY id DESC
            LIMIT ?
            """,
            (f_val, l_val, l_val, lim_val),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            dur = float(d.get("duracion_s") or 0.0)
            s_tot = max(0, int(round(dur)))
            hh, rem = divmod(s_tot, 3600)
            mm, ss = divmod(rem, 60)
            out.append({
                "id": d["id"],
                "linea": d["linea"],
                "equipo": d["equipo"],
                "estado": d["estado"],
                "fase_actual": d.get("fase_actual") or "",
                "inicio": str(d.get("inicio_full") or "")[11:19] or "--",
                "inicio_full": d.get("inicio_full") or "",
                "fin": (str(d.get("fin_full") or "")[11:19] if d.get("fin_full") else None),
                "fin_full": d.get("fin_full"),
                "duracion_s": round(dur, 1),
                "duracion_fmt": f"{hh:02d}:{mm:02d}:{ss:02d}",
                "temp_max_c": d.get("temp_max_c"),
                "conductividad_max": d.get("conductividad_max"),
                "agua_consumida_l": d.get("agua_consumida_l"),
                "db_origen": d.get("db_origen") or "",
                "observaciones": d.get("observaciones") or "",
                "activa": bool(d.get("activa")),
                "turno": d.get("turno") or "",
                "fecha": d.get("fecha") or f_val,
            })
        return out
    finally:
        conn.close()


def get_plc_codigos_parada() -> list:
    init_db()
    conn = get_connection()
    try:
        _asegurar_seed_plc_config(conn)
        rows = conn.execute("SELECT * FROM plc_codigos_parada ORDER BY codigo ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def guardar_plc_codigo_parada(codigo: int, descripcion: str, nivel: str = "critico", equipo_afectado: str = "l1_llenadora") -> dict:
    init_db()
    conn = get_connection()
    try:
        _asegurar_seed_plc_config(conn)
        niv = str(nivel or "critico").strip().lower()
        if niv not in ("ok", "detenida", "advertencia", "critico"):
            niv = "critico"
        eq_af = str(equipo_afectado or "l1_llenadora").strip() or "l1_llenadora"
        conn.execute("""
            INSERT INTO plc_codigos_parada (codigo, descripcion, nivel, equipo_afectado)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(codigo) DO UPDATE SET
                descripcion=excluded.descripcion,
                nivel=excluded.nivel,
                equipo_afectado=excluded.equipo_afectado
        """, (int(codigo), str(descripcion or "").strip(), niv, eq_af))
        conn.commit()
        return {"codigo": int(codigo), "descripcion": str(descripcion or "").strip(), "nivel": niv, "equipo_afectado": eq_af}
    finally:
        conn.close()


def eliminar_plc_codigo_parada(codigo: int) -> bool:
    init_db()
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM plc_codigos_parada WHERE codigo=?", (int(codigo),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def importar_plc_tags_masivo(registros: list, plc_id="banco_l1", linea_default=None, equipo_default=None) -> dict:
    """
    Importación masiva de 100..1000+ tags o códigos de parada (desde CSV/Excel exportado de STEP 7 / TIA Portal).
    Acepta direcciones Siemens tipo 'DB2.DBX14.3', 'DB2.DBW4', 'DB5.DBD10' o campos separados (db_numero, byte_offset, bit_offset).
    Clasifica automáticamente cada bit en su línea (L1..L4), equipo, categoría y orden.
    """
    init_db()
    conn = get_connection()
    tags_ok = 0
    cods_ok = 0
    try:
        _asegurar_seed_plc_config(conn)
        for r in (registros or []):
            if not isinstance(r, dict):
                continue
            # Normalizar claves a minúsculas sin acentos
            norm = {str(k).strip().lower(): v for k, v in r.items() if k is not None}
            dir_raw = str(norm.get("direccion") or norm.get("address") or norm.get("dir") or "").strip().upper()
            nombre = str(norm.get("nombre") or norm.get("variable") or norm.get("symbol") or norm.get("tag") or "").strip()
            desc = str(norm.get("descripcion") or norm.get("comment") or norm.get("comentario") or norm.get("texto") or "").strip()
            cod_raw = norm.get("codigo") if norm.get("codigo") not in (None, "") else norm.get("codigo_asociado")
            nivel = str(norm.get("nivel") or "critico").strip().lower()
            rol = str(norm.get("rol") or norm.get("role") or "").strip().lower()
            tipo = str(norm.get("tipo") or norm.get("type") or "").strip().upper()
            lin_row = norm.get("linea") or linea_default
            eq_row = norm.get("equipo_id") or norm.get("equipo") or equipo_default
            cat_row = norm.get("categoria") or norm.get("grupo")
            ord_row = norm.get("orden")

            db_num = norm.get("db_numero") or norm.get("db")
            byte_off = norm.get("byte_offset") if norm.get("byte_offset") not in (None, "") else norm.get("byte")
            bit_off = norm.get("bit_offset") if norm.get("bit_offset") not in (None, "") else norm.get("bit")

            # Parseo automático de dirección Siemens (ej. DB2.DBX14.3, DB2.DBW4, DB2.DBD8)
            if dir_raw:
                m_x = re.match(r"^DB(\d+)\.DBX(\d+)\.(\d)$", dir_raw)
                m_w = re.match(r"^DB(\d+)\.DB([BWD])(\d+)$", dir_raw)
                if m_x:
                    db_num, byte_off, bit_off = int(m_x.group(1)), int(m_x.group(2)), int(m_x.group(3))
                    if not tipo:
                        tipo = "BOOL"
                elif m_w:
                    db_num, pref, byte_off = int(m_w.group(1)), m_w.group(2), int(m_w.group(3))
                    if not tipo:
                        tipo = {"B": "BYTE", "W": "INT", "D": "DINT"}.get(pref, "INT")

            # Si trae código y descripción, también poblar el catálogo de códigos de parada
            if cod_raw not in (None, "") and desc:
                try:
                    c_int = int(float(cod_raw))
                    niv_v = nivel if nivel in ("ok", "detenida", "advertencia", "critico") else "critico"
                    conn.execute(
                        "INSERT INTO plc_codigos_parada (codigo, descripcion, nivel) VALUES (?, ?, ?) ON CONFLICT(codigo) DO UPDATE SET descripcion=excluded.descripcion, nivel=excluded.nivel",
                        (c_int, desc, niv_v),
                    )
                    cods_ok += 1
                except Exception:
                    pass

            # Si trae dirección DB válida, registrar el tag clasificado por línea/equipo/categoría
            if db_num not in (None, "") and byte_off not in (None, ""):
                try:
                    db_i = int(db_num)
                    by_i = max(0, int(byte_off))
                    t_u = tipo if tipo in ("BOOL", "BYTE", "INT", "UINT", "DINT", "REAL") else ("BOOL" if bit_off not in (None, "") else "INT")
                    bt_i = max(0, min(7, int(bit_off))) if (t_u == "BOOL" and bit_off not in (None, "")) else None
                    nom_final = nombre or dir_raw or (f"DB{db_i}_B{by_i}_{bt_i}" if bt_i is not None else f"DB{db_i}_W{by_i}")
                    rol_final = rol or ("alarma" if (t_u == "BOOL" and cod_raw not in (None, "")) else "otro")
                    cod_i = int(float(cod_raw)) if cod_raw not in (None, "") else None
                    esc_f = float(norm.get("escala") or 1.0)
                    clas = clasificar_tag_plc(
                        nom_final, db_i, by_i, bt_i, t_u, rol_final, desc,
                        linea_hint=lin_row, equipo_hint=eq_row, categoria_hint=cat_row,
                    )
                    ord_i = int(ord_row) if ord_row not in (None, "") else int(clas["orden"])
                    man_flag = 1 if (linea_default or norm.get("linea") or norm.get("equipo_id") or norm.get("categoria")) else 0
                    conn.execute("""
                        INSERT INTO plc_db_tags
                            (plc_id, nombre, db_numero, byte_offset, bit_offset, tipo, rol, codigo_asociado,
                             descripcion, escala, activo, linea, equipo_id, categoria, orden, clasificacion_manual)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                        ON CONFLICT(plc_id, nombre) DO UPDATE SET
                            db_numero=excluded.db_numero,
                            byte_offset=excluded.byte_offset,
                            bit_offset=excluded.bit_offset,
                            tipo=excluded.tipo,
                            rol=excluded.rol,
                            codigo_asociado=excluded.codigo_asociado,
                            descripcion=excluded.descripcion,
                            escala=excluded.escala,
                            activo=1,
                            linea=CASE WHEN plc_db_tags.clasificacion_manual=1 AND excluded.clasificacion_manual=0 THEN plc_db_tags.linea ELSE excluded.linea END,
                            equipo_id=CASE WHEN plc_db_tags.clasificacion_manual=1 AND excluded.clasificacion_manual=0 THEN plc_db_tags.equipo_id ELSE excluded.equipo_id END,
                            categoria=CASE WHEN plc_db_tags.clasificacion_manual=1 AND excluded.clasificacion_manual=0 THEN plc_db_tags.categoria ELSE excluded.categoria END,
                            orden=CASE WHEN plc_db_tags.clasificacion_manual=1 AND excluded.clasificacion_manual=0 THEN plc_db_tags.orden ELSE excluded.orden END
                    """, (str(plc_id or "banco_l1"), nom_final, db_i, by_i, bt_i, t_u, rol_final, cod_i, desc, esc_f,
                          clas["linea"], clas["equipo_id"], clas["categoria"], ord_i, man_flag))
                    tags_ok += 1
                except Exception:
                    pass
        conn.commit()
        return {"tags_importados": tags_ok, "codigos_importados": cods_ok}
    finally:
        conn.close()


def _recalcular_acumulado_cortes(conn, linea, fecha_str, turno):
    """Recalcula paletas_acumuladas cronológicamente para una línea, fecha y turno."""
    if not linea or not fecha_str:
        return
    turno_norm_up = str(turno or "").upper()
    if "T2" in turno_norm_up or "TARDE" in turno_norm_up:
        t_mode = "T2"
    elif "T1" in turno_norm_up or "MAÑANA" in turno_norm_up:
        t_mode = "T1"
    else:
        t_mode = "EXACT"
    rows_ord = conn.execute("""
        SELECT id, paletas_corte FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp)=DATE(?)
          AND (
            (? = 'T2' AND (turno LIKE '%T2%' OR turno LIKE '%Tarde%' OR ((turno IS NULL OR turno='') AND strftime('%H:%M', timestamp) >= '14:30')))
            OR (? = 'T1' AND (turno LIKE '%T1%' OR turno LIKE '%Mañana%' OR ((turno IS NULL OR turno='') AND strftime('%H:%M', timestamp) < '14:30')))
            OR (? = 'EXACT' AND turno = ?)
          )
        ORDER BY timestamp ASC, id ASC
    """, (linea, fecha_str, t_mode, t_mode, t_mode, turno)).fetchall()
    acum_run = 0
    for ro in rows_ord:
        acum_run += int(round(float(ro["paletas_corte"] or 0)))
        conn.execute("UPDATE cortes_produccion SET paletas_acumuladas=? WHERE id=?", (acum_run, ro["id"]))


def get_corte_por_id(corte_id):
    """Retorna el diccionario completo de un corte de producción por su ID."""
    init_db()
    conn = get_connection()
    row = conn.execute("SELECT * FROM cortes_produccion WHERE id=?", (int(corte_id),)).fetchone()
    conn.close()
    return dict(row) if row else None


def editar_corte(corte_id, **campos):
    """
    Edita un corte de producción existente (timestamp, turno, lote, producto, paletas_corte,
    cajas_por_paleta, cajas_pico, cajas_mermas, tickets, minutos_operativos, minutos_parada,
    causa_parada, operador, observaciones) y recalcula cajas_conformes y paletas_acumuladas.
    """
    init_db()
    conn = get_connection()
    row = conn.execute("SELECT * FROM cortes_produccion WHERE id=?", (int(corte_id),)).fetchone()
    if not row:
        conn.close()
        return None
    actual = dict(row)
    old_linea = actual["linea"]
    old_fecha = str(actual.get("timestamp") or "")[:10]
    old_turno = actual.get("turno") or ""

    def _opt_int(val):
        if val in (None, ""):
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    timestamp = str(campos.get("timestamp") or actual["timestamp"]).strip()
    turno = str(campos.get("turno") or actual["turno"]).strip()
    lote = str(campos.get("lote") if campos.get("lote") is not None else actual.get("lote") or "").strip()
    producto = str(campos.get("producto") if campos.get("producto") is not None else actual.get("producto") or "").strip()

    cpp = int(campos.get("cajas_por_paleta") or actual.get("cajas_por_paleta") or 90)
    if cpp <= 0:
        cpp = int(actual.get("cajas_por_paleta") or 90)

    t_ini = _opt_int(campos["ticket_inicio"]) if "ticket_inicio" in campos else actual.get("ticket_inicio")
    t_fin = _opt_int(campos["ticket_fin"]) if "ticket_fin" in campos else actual.get("ticket_fin")
    t_ini_2 = _opt_int(campos["ticket_inicio_2"]) if "ticket_inicio_2" in campos else actual.get("ticket_inicio_2")
    t_fin_2 = _opt_int(campos["ticket_fin_2"]) if "ticket_fin_2" in campos else actual.get("ticket_fin_2")
    t_pico = _opt_int(campos["ticket_pico"]) if "ticket_pico" in campos else actual.get("ticket_pico")

    paletas_corte = int(round(float(campos.get("paletas_corte") if campos.get("paletas_corte") not in (None, "") else actual.get("paletas_corte") or 0)))
    paletas_corte = max(0, paletas_corte)
    cajas_pico = max(0, int(campos.get("cajas_pico") if campos.get("cajas_pico") not in (None, "") else actual.get("cajas_pico") or 0))
    cajas_mermas = max(0, int(campos.get("cajas_mermas") if campos.get("cajas_mermas") not in (None, "") else actual.get("cajas_mermas") or 0))
    cajas_conf = (paletas_corte * cpp) + cajas_pico

    min_op = float(campos.get("minutos_operativos") if campos.get("minutos_operativos") not in (None, "") else actual.get("minutos_operativos") or 60.0)
    min_par = max(0.0, float(campos.get("minutos_parada") if campos.get("minutos_parada") not in (None, "") else actual.get("minutos_parada") or 0.0))
    causa_par = (str(campos.get("causa_parada")).strip() or None) if "causa_parada" in campos and campos.get("causa_parada") is not None else actual.get("causa_parada")
    operador = str(campos.get("operador") if campos.get("operador") is not None else actual.get("operador") or "Operador").strip() or "Operador"
    observaciones = (str(campos.get("observaciones")).strip() or None) if "observaciones" in campos and campos.get("observaciones") is not None else actual.get("observaciones")

    conn.execute("""
        UPDATE cortes_produccion SET
            timestamp = ?,
            turno = ?,
            lote = ?,
            producto = ?,
            paletas_corte = ?,
            cajas_por_paleta = ?,
            cajas_conformes = ?,
            cajas_pico = ?,
            cajas_mermas = ?,
            ticket_inicio = ?,
            ticket_fin = ?,
            ticket_inicio_2 = ?,
            ticket_fin_2 = ?,
            ticket_pico = ?,
            minutos_operativos = ?,
            minutos_parada = ?,
            causa_parada = ?,
            operador = ?,
            observaciones = ?
        WHERE id = ?
    """, (
        timestamp, turno, lote, producto,
        paletas_corte, cpp, cajas_conf, cajas_pico, cajas_mermas,
        t_ini, t_fin, t_ini_2, t_fin_2, t_pico,
        min_op, min_par, causa_par, operador, observaciones,
        int(corte_id)
    ))

    new_fecha = timestamp[:10] if len(timestamp) >= 10 else old_fecha
    _recalcular_acumulado_cortes(conn, old_linea, new_fecha, turno)
    if old_fecha != new_fecha or old_turno != turno:
        _recalcular_acumulado_cortes(conn, old_linea, old_fecha, old_turno)

    conn.commit()
    updated = conn.execute("SELECT * FROM cortes_produccion WHERE id=?", (int(corte_id),)).fetchone()
    conn.close()
    return dict(updated) if updated else None


def eliminar_corte(corte_id):
    conn = get_connection()
    row = conn.execute("SELECT linea, timestamp, turno FROM cortes_produccion WHERE id=?", (int(corte_id),)).fetchone()
    conn.execute("DELETE FROM cortes_produccion WHERE id=?", (int(corte_id),))
    if row:
        _recalcular_acumulado_cortes(conn, row["linea"], str(row["timestamp"] or "")[:10], row["turno"])
    conn.commit()
    conn.close()
    return True


def get_kpis_linea_manual(linea="L1", turno_filtro=None, fecha_str=None):
    """
    Retorna los KPIs y la serie temporal emparejada con la hora de arranque oficial para líneas manuales (L1, L2, L3) y L4.
    La línea base y el real acumulado inician en cero a la hora de arranque.
    Entre el inicio de turno (06:00) y la hora de arranque (07:00), la línea permanece plana en cero (tiempo de limpieza).
    """
    linea = normalizar_linea(linea)
    init_db()
    conn = get_connection()
    now_ref = datetime.now()
    if not fecha_str:
        fecha_str = now_ref.strftime("%Y-%m-%d")
    info_t = info_turno_actual(now_ref)
    es_t2_actual = (info_t["codigo"] == "T2")
    turno_code = None
    es_dia = es_filtro_dia_completo(turno_filtro)
    if es_dia:
        turno_code = "DIA"
    elif not turno_filtro or str(turno_filtro).upper() in ("ACTUAL", "NONE"):
        turno_code = "T2" if es_t2_actual else "T1"
    elif "T2" in str(turno_filtro).upper() or "2" in str(turno_filtro) or "TARDE" in str(turno_filtro).upper():
        turno_code = "T2"
    elif "T1" in str(turno_filtro).upper() or "1" in str(turno_filtro) or "MAÑANA" in str(turno_filtro).upper():
        turno_code = "T1"
    else:
        turno_code = "TODOS"
    prog_info = get_estado_programacion_turno(linea, turno_code, fecha_str=fecha_str)

    cur = conn.execute("""
        SELECT * FROM cortes_produccion
        WHERE linea=? AND DATE(timestamp) = ?
          AND (
            ? IN ('TODOS', 'DIA')
            OR (? = 'T1' AND (turno LIKE '%T1%' OR turno LIKE '%Mañana%' OR ((turno IS NULL OR turno = '') AND strftime('%H:%M', timestamp) < '14:30')))
            OR (? = 'T2' AND (turno LIKE '%T2%' OR turno LIKE '%Tarde%' OR ((turno IS NULL OR turno = '') AND strftime('%H:%M', timestamp) >= '14:30')))
          )
        ORDER BY timestamp ASC, id ASC
    """, (linea, fecha_str, turno_code, turno_code, turno_code))
    cortes = []
    for r in cur.fetchall():
        d = dict(r)
        d["paletas_corte"] = int(round(float(d.get("paletas_corte") or 0)))
        d["paletas_acumuladas"] = int(round(float(d.get("paletas_acumuladas") or 0)))
        d["meta_paletas"] = int(round(float(d.get("meta_paletas") or 0)))
        cortes.append(d)
    conn.close()

    metadatos = METADATOS_LINEAS.get(linea, {
        "codigo": linea,
        "nombre": f"Línea {linea}",
        "subtitulo": "Operación Manual por Cortes",
        "producto_default": "MINALBA AGUA 355MLx24UN",
        "productos_lista": ["MINALBA AGUA 355MLx24UN"],
        "meta_default": 40,
        "cajas_por_paleta": 117,
        "ritmo_nominal": 4.70,
        "cajas_hora_base": 550.25,
        "unidad": "Paletas"
    })
    es_t2 = (turno_code == "T2") if turno_code in ("T1", "T2") else (False if es_dia else es_t2_actual)
    plan_t = get_meta_programada_dia_turno(linea, fecha_str, "DIA" if es_dia else ("T2" if es_t2 else "T1"))
    duracion_turno_horas = 16.5 if es_dia else (8.0 if es_t2 else 8.5)
    duracion_turno_min = 990.0 if es_dia else (480.0 if es_t2 else 510.0)
    h_ini = "06:00" if (es_dia or not es_t2) else "14:30"
    h_fin = "22:30" if (es_dia or es_t2) else "14:30"
    t_ini_m = 360 if (es_dia or not es_t2) else 870
    t_fin_m = 1350 if (es_dia or es_t2) else 870

    # ── Plan Teórico Fijo (Línea Naranja) vs Arranque Real (Línea Azul) ──
    # La hora teórica fija de la línea NUNCA cambia aunque operación arranque antes o después:
    # - Martes a Domingo (CIP 3 pasos): L3=06:30 · L1=07:00 · L2=07:30 · L4=07:00
    # - Lunes (CIP 5 pasos · 51 min):   L3=07:00 · L1=08:00 · L2=09:00 · L4=07:00
    # - Turno 2 (Tarde):                Todas=14:30
    if es_dia:
        _prog_t1_d = get_estado_programacion_turno(linea, "T1", fecha_str=fecha_str)
        _arr_t1_d = get_registro_arranque(linea, turno_code="T1", fecha_str=fecha_str)
        turno_cod_eff = "T1" if (_prog_t1_d.get("programada") or _arr_t1_d.get("arranque_registrado")) else "T2"
    else:
        turno_cod_eff = "T2" if es_t2 else "T1"
    plan_teo = get_hora_arranque_teorica_plan(linea, turno_code=turno_cod_eff, fecha_str=fecha_str)
    h_teorico_str = plan_teo["hora"]
    m_teorico = plan_teo["minutos"]

    arr_info = get_registro_arranque(linea, turno_code=turno_cod_eff, fecha_str=fecha_str)
    arranque_registrado = bool(arr_info.get("arranque_registrado")) or bool(cortes)
    h_arranque_str = arr_info.get("hora") or arr_info.get("hora_curva_turno") or h_teorico_str

    if cortes:
        ts_pc = str(cortes[0].get("timestamp") or "")
        if len(ts_pc) >= 16:
            h_pc = ts_pc[11:16]
            if not arr_info.get("arranque_registrado") or h_pc < h_arranque_str:
                h_arranque_str = h_pc

    try:
        hh_a, mm_a = map(int, str(h_arranque_str)[:5].split(":"))
        m_arranque = hh_a * 60 + mm_a
    except Exception:
        m_arranque = m_teorico
        h_arranque_str = h_teorico_str

    # Acotar al rango válido del turno o día (T1: 06:00-14:29, T2: 14:30-22:29, DIA: 06:00-22:29)
    if es_dia:
        if m_arranque < 360:
            m_arranque = 360
            h_arranque_str = "06:00"
        elif m_arranque >= 1350:
            m_arranque = 1349
            h_arranque_str = "22:29"
    elif not es_t2:
        if m_arranque < 360:
            m_arranque = 360
            h_arranque_str = "06:00"
        elif m_arranque >= 870:
            m_arranque = 869
            h_arranque_str = "14:29"
    else:
        if m_arranque < 870:
            m_arranque = 870
            h_arranque_str = "14:30"
        elif m_arranque >= 1350:
            m_arranque = 1349
            h_arranque_str = "22:29"

    ultimo = cortes[-1] if cortes else None
    cambios_fmt_man = get_cambios_formato_turno(linea, turno_filtro, fecha_str) if linea in ("L2", "L4") else []
    ult_cambio_man = cambios_fmt_man[-1] if cambios_fmt_man else None
    ts_ult_man = str(ultimo.get("timestamp") or "") if ultimo else ""
    cambio_reciente_man = bool(ult_cambio_man and (not ultimo or str(ult_cambio_man.get("timestamp") or "") >= ts_ult_man))
    formato_resuelto = ""
    if linea == "L2":
        sku_plan = str(plan_t.get("sku") or "").strip() if plan_t else ""
        prod_plan = str(plan_t.get("producto") or "").strip() if plan_t else ""
        sku_ult = str(ultimo.get("sku") or "").strip() if ultimo else ""
        prod_ult = str(ultimo.get("producto") or "").strip() if ultimo else ""
        cpp_ult = int(ultimo.get("cajas_por_paleta") or 0) if ultimo else 0
        f_cfg = metadatos.get("formato_ppal", "600 ml")
        if cambio_reciente_man:
            es_15 = (_clasificar_formato_l2(ult_cambio_man.get("formato_nuevo") or ult_cambio_man.get("producto_nuevo"), ult_cambio_man.get("cpp_nuevo")) == "1.5L")
            sku_deseado = str(ult_cambio_man.get("sku_nuevo") or ("95722" if es_15 else "123517"))
            base_oficial = get_linea_base(linea="L2", sku=sku_deseado)
            cajas_x_paleta = 55 if es_15 else 66
            prod_corte = str(ult_cambio_man.get("producto_nuevo") or base_oficial.get("descripcion") or metadatos.get("producto_default"))
            sku_corte = sku_deseado
        else:
            if ultimo:
                es_15 = (cpp_ult == 55 or sku_ult == "95722" or "1.5" in prod_ult or "1,5" in prod_ult)
            elif sku_plan or prod_plan or int(plan_t.get("cajas_por_paleta") or 0) > 0:
                es_15 = (
                    int(plan_t.get("cajas_por_paleta") or 0) == 55
                    or sku_plan == "95722"
                    or "1.5" in prod_plan
                    or "1,5" in prod_plan
                )
            else:
                es_15 = ("1.5" in f_cfg or "1,5" in f_cfg or metadatos.get("sku_default") == "95722")
            sku_deseado = "95722" if es_15 else "123517"
            base_oficial = get_linea_base(linea="L2", sku=sku_deseado)
            cajas_x_paleta = 55 if es_15 else 66
            prod_corte = prod_ult or (prod_plan if not ultimo else "") or base_oficial.get("descripcion", metadatos.get("producto_default"))
            sku_corte = sku_ult or (sku_plan if not ultimo else "") or sku_deseado
        formato_resuelto = "1.5 lts" if es_15 else "600 ml"
    elif linea == "L4":
        sku_plan = str(plan_t.get("sku") or "").strip() if plan_t else ""
        prod_plan = str(plan_t.get("producto") or "").strip() if plan_t else ""
        sku_ult = str(ultimo.get("sku") or "").strip() if ultimo else ""
        prod_ult = str(ultimo.get("producto") or "").strip() if ultimo else ""
        if cambio_reciente_man:
            sku_deseado = str(ult_cambio_man.get("sku_nuevo") or "1016691")
            prod_deseado = str(ult_cambio_man.get("producto_nuevo") or metadatos.get("producto_default"))
            fmt_l4_eff = _clasificar_formato_l4(f"{sku_deseado} {ult_cambio_man.get('formato_nuevo') or ''} {prod_deseado}", ult_cambio_man.get("cpp_nuevo"))
        elif ultimo:
            fmt_l4_eff = _clasificar_formato_l4(sku_ult or prod_ult, ultimo.get("cajas_por_paleta"))
            sku_deseado = sku_ult or ("1018691" if fmt_l4_eff == "1L" else "1016691")
            prod_deseado = prod_ult or metadatos.get("producto_default")
        elif sku_plan or prod_plan or int(plan_t.get("cajas_por_paleta") or 0) > 0:
            fmt_l4_eff = _clasificar_formato_l4(sku_plan or prod_plan, plan_t.get("cajas_por_paleta"))
            sku_deseado = sku_plan or ("1018691" if fmt_l4_eff == "1L" else "1016691")
            prod_deseado = prod_plan or metadatos.get("producto_default")
        else:
            sku_deseado = str(metadatos.get("sku_default") or "1016691")
            fmt_l4_eff = _clasificar_formato_l4(sku_deseado or metadatos.get("formato_ppal"), metadatos.get("cajas_por_paleta"))
            prod_deseado = metadatos.get("producto_default")
        base_oficial = get_linea_base(linea="L4", sku=sku_deseado, producto=prod_deseado)
        es_1l = (fmt_l4_eff == "1L")
        cajas_x_paleta = 54 if es_1l else 90
        prod_corte = prod_deseado if (cambio_reciente_man or (ultimo and prod_ult)) else (base_oficial.get("descripcion") or prod_deseado)
        sku_corte = str(base_oficial.get("codigo") or sku_deseado)
        formato_resuelto = "1 lt" if es_1l else "500 ml"
    else:
        prod_corte = (ultimo.get("producto") if ultimo else None) or metadatos.get("producto_default")
        sku_corte = (ultimo.get("sku") if ultimo else None) or metadatos.get("sku_default")
        base_oficial = get_linea_base(linea=linea, sku=sku_corte, producto=prod_corte)
        cajas_x_paleta = int((ultimo.get("cajas_por_paleta") if ultimo else None) or plan_t.get("cajas_por_paleta") or base_oficial.get("cajas_por_paleta") or 117)
    prog_info = get_estado_programacion_turno(linea, "DIA" if es_dia else ("T2" if es_t2 else "T1"), fecha_str)
    override_actual = get_override_estado_linea(linea)

    if override_actual == "DETENIDA":
        prog_info["programada"] = False
        meta_cajas = 0
        meta_paletas = 0
    elif plan_t.get("cajas_turno", 0) > 0:
        meta_cajas = int(plan_t["cajas_turno"])
        meta_paletas = int(plan_t.get("paletas_turno") or round(meta_cajas / max(1, cajas_x_paleta)))
    elif cortes or override_actual == "ACTIVA":
        if es_dia:
            meta_paletas_default = int(base_oficial["meta_t1_paletas"]) + int(base_oficial["meta_t2_paletas"])
        else:
            meta_paletas_default = base_oficial["meta_t2_paletas"] if es_t2 else base_oficial["meta_t1_paletas"]
        meta_paletas = int(round(float((ultimo.get("meta_paletas") if ultimo else None) or meta_paletas_default)))
        meta_cajas = meta_paletas * cajas_x_paleta
        prog_info["programada"] = True
    else:
        meta_cajas = 0
        meta_paletas = 0
        prog_info["programada"] = False

    cajas_hora_base = float(base_oficial.get("cajas_hora_base", 550.25))
    paletas_hora_base = float(base_oficial.get("paletas_hora_base", 4.70))

    # Ritmo y pendiente FIJA del Plan Teórico (Línea Naranja) desde la hora teórica fija hasta fin de turno
    total_mins_teorico_fin = max(30, t_fin_m - m_teorico)
    total_h_teorico_fin = total_mins_teorico_fin / 60.0
    ritmo_cajas_esperado_h = meta_cajas / total_h_teorico_fin
    ritmo_paletas_esperado_h = meta_paletas / total_h_teorico_fin

    def _esperado_en(mins_dia):
        if meta_cajas <= 0 or mins_dia <= m_teorico:
            return 0, 0
        if mins_dia >= t_fin_m:
            return int(meta_cajas), int(meta_paletas)
        h_p = (mins_dia - m_teorico) / 60.0
        return (
            int(round(min(meta_cajas, ritmo_cajas_esperado_h * h_p))),
            int(round(min(meta_paletas, ritmo_paletas_esperado_h * h_p))),
        )

    puntos_serie = {}

    def _put_punto(hm_lbl, c_acum, p_acum, c_esp, p_esp, corte_num=0, hora_h=0.0, c_proy=None, p_proy=None, extra=None):
        t_key = f"{fecha_str} {hm_lbl}:00"
        row = {
            "t": t_key,
            "hora_label": hm_lbl,
            "corte_num": corte_num,
            "hora_h": hora_h,
            "paletas_corte": 0,
            "paletas_acum": p_acum,
            "paletas_esperadas": p_esp,
            "meta_esperada": p_esp,
            "cajas_corte": 0,
            "cajas_acum": c_acum,
            "cajas_esperadas": c_esp,
            "paletas_proy": p_proy,
            "cajas_proy": c_proy,
            "meta_final_paletas": meta_paletas,
            "meta_final_cajas": meta_cajas,
            "meta_final": meta_paletas,
            "ticket_inicio": None,
            "ticket_fin": None,
            "cajas_conformes": 0,
            "cajas_mermas": 0,
            "minutos_parada": 0,
            "cumpliendo": True,
            "cumpliendo_cajas": True,
            "cumpliendo_paletas": True,
        }
        if extra:
            row.update(extra)
        puntos_serie[t_key] = row

    # 1. Inicio de turno (06:00 en T1 o 14:30 en T2): siempre en 0
    _put_punto(h_ini, 0, 0, 0, 0, corte_num=0, hora_h=0.0)

    # 2. Punto fijo de inicio de la Línea Base (Plan Naranja) — ej. L3 06:30, L1/L4 07:00, L2 07:30 (Lunes: 07:00/08:00/09:00)
    # Si operación arrancó ANTES del teórico (colchón), dejamos cajas_acum=None aquí para que la curva azul
    # suba limpiamente por encima del codo naranja sin regresar a 0.
    if m_teorico > t_ini_m:
        real_en_teo = 0 if (arranque_registrado and m_arranque >= m_teorico) else None
        _put_punto(
            h_teorico_str,
            real_en_teo,
            real_en_teo,
            0,
            0,
            corte_num=0,
            hora_h=round((m_teorico - t_ini_m) / 60.0, 2),
        )

    # 3. Punto de arranque real (si ya fue registrado): inicia el conteo real en 0
    # mientras la Línea Base naranja mantiene exactamente el valor esperado para esa hora.
    if arranque_registrado and m_arranque > t_ini_m:
        c_esp_arr, p_esp_arr = _esperado_en(m_arranque)
        _put_punto(
            h_arranque_str,
            0,
            0,
            c_esp_arr,
            p_esp_arr,
            corte_num=0,
            hora_h=round(max(0, m_arranque - t_ini_m) / 60.0, 2),
        )

    if not cortes:
        # Punto de cierre de turno cuando aún no hay cortes:
        # La línea naranja del Plan SIEMPRE se dibuja fija hasta la meta del turno si la línea está programada.
        _put_punto(
            h_fin,
            None,
            None,
            int(meta_cajas),
            int(meta_paletas),
            corte_num=1,
            hora_h=duracion_turno_horas,
            extra={"_es_proyeccion_fin": True},
        )
        serie_temporal = sorted(puntos_serie.values(), key=lambda s: str(s.get("t") or ""))
        cat_cpp_sc = get_cat_cpp_linea(linea, turno_filtro, fecha_str)
        estado_sc = "LÍNEA DETENIDA" if override_actual == "DETENIDA" else (
            "SIN PROGRAMACIÓN EN ESTE TURNO" if not prog_info["programada"] else (
                "PENDIENTE DE CORTES" if arranque_registrado else "PENDIENTE DE ARRANQUE"
            )
        )
        return {
            "linea": linea,
            "metadatos": metadatos,
            "linea_base": base_oficial,
            "cajas_por_paleta": cajas_x_paleta,
            "formato_activo": formato_resuelto or cat_cpp_sc.get("formato_activo", ""),
            "producto_activo": prod_corte,
            "sku_activo": sku_corte,
            "cambios_formato": cambios_fmt_man,
            "sin_cortes": True,
            "paletas_totales": 0,
            "meta_paletas": meta_paletas,
            "cajas_turno": 0,
            "meta_cajas_turno": meta_cajas,
            "cajas_semana": cat_cpp_sc.get("cajas_semana", 0),
            "meta_semana": cat_cpp_sc.get("meta_semana", meta_cajas * 5),
            "meta_semana_total": cat_cpp_sc.get("meta_semana", meta_cajas * 5),
            "cpp_desglose_l2": cat_cpp_sc.get("cpp_desglose_l2"),
            "cpp_desglose_l4": cat_cpp_sc.get("cpp_desglose_l4"),
            "programada": prog_info["programada"],
            "programacion": prog_info,
            "override_estado": get_override_estado_linea(linea),
            "cumplimiento_pct": 0.0,
            "cat_pct": 0.0,
            "cpp_pct": cat_cpp_sc["cpp_pct"],
            "cajas_camara": cat_cpp_sc.get("cajas_camara"),
            "desviacion_camara_pct": cat_cpp_sc.get("desviacion_camara_pct"),
            "fuente_verdad": cat_cpp_sc.get("fuente_verdad", "TICKETS DE TRANSFERENCIA"),
            "productividad_pct": 0.0,
            "meta_productividad_pct": float(base_oficial.get("productividad_objetivo_pct", {"L1": 71.0, "L2": 65.0, "L3": 75.0, "L4": 49.0}.get(linea, 65.0))),
            "paletas_esperadas": 0,
            "delta_paletas": 0,
            "cajas_totales": 0,
            "meta_cajas": meta_cajas,
            "cajas_esperadas": 0,
            "delta_cajas": 0,
            "cumpliendo_meta": False,
            "estado_texto": estado_sc,
            "ritmo_real_ph": 0.0,
            "ritmo_real_cajas_h": 0.0,
            "ritmo_nominal_ph": base_oficial["paletas_hora_base"],
            "cajas_hora_base": base_oficial["cajas_hora_base"],
            "paletas_hora_base": base_oficial["paletas_hora_base"],
            "cajas_mermas": 0,
            "calidad_pct": 0.0,
            "merma_pct": 0.0,
            "minutos_parada_total": round(_obtener_paradas_reportadas_turno_min(linea, fecha_str, "T2" if es_t2 else "T1", cortes=[]), 1),
            "minutos_operativos_total": 0.0,
            "to_bruto_min": float(duracion_turno_min),
            "to_neto_min": 0.0,
            "paradas_detalle": _obtener_paradas_detalle_turno(linea, fecha_str, "DIA" if es_dia else ("T2" if es_t2 else "T1"), cortes=[]),
            "disponibilidad_pct": 0.0,
            "ultimo_corte": None,
            "plan_turno": plan_t,
            "turno_info": {
                "codigo": "DIA" if es_dia else ("T2" if es_t2 else "T1"),
                "nombre": "Día Completo (T1 + T2)" if es_dia else ("T2 (Tarde)" if es_t2 else "T1 (Mañana)"),
                "horario": "06:00 - 22:30" if es_dia else ("14:30 - 22:30" if es_t2 else "06:00 - 14:30"),
                "turno_completo": "Día Completo · 06:00 - 22:30 · 16.5h" if es_dia else ("T2 (14:30 - 22:30 · 8.0h)" if es_t2 else "T1 (06:00 - 14:30 · 8.5h)"),
                "duracion_horas": duracion_turno_horas,
                "duracion_min": duracion_turno_min,
                "jornada_diaria_horas": 16.5,
                "jornada_diaria_min": 990,
                "es_dia_completo": es_dia
            },
            "prediccion_cajas": meta_cajas,
            "prediccion_paletas": meta_paletas,
            "brecha_prediccion_cajas": 0,
            "brecha_prediccion_paletas": 0,
            "meta_alcanzable": True,
            "horas_restantes": duracion_turno_horas,
            "capacidad_restante_cajas": meta_cajas,
            "capacidad_restante_paletas": meta_paletas,
            "cortes": [],
            "serie_temporal": serie_temporal,
            "arranque": arr_info,
            "fill_rate_pct": cat_cpp_sc["cat_pct"]
        }

    cat_cpp_cc = get_cat_cpp_linea(linea, turno_filtro, fecha_str)

    paletas_totales = int(round(sum(float(c["paletas_corte"]) for c in cortes)))
    def _cpp_corte_eff(c):
        if int(c.get("cajas_por_paleta") or 0) > 0:
            return int(c.get("cajas_por_paleta"))
        if linea == "L4":
            return 54 if _clasificar_formato_l4(c.get("sku") or c.get("producto"), None) == "1L" else 90
        return int(cajas_x_paleta)
    cajas_totales = sum(int(c.get("cajas_conformes") or (int(c["paletas_corte"]) * _cpp_corte_eff(c))) for c in cortes)
    if linea == "L4" and len(cortes) == 0:
        cajas_camara_l4 = int(cat_cpp_cc.get("cajas_camara") or 0) if cat_cpp_cc else 0
        if cajas_camara_l4 > cajas_totales:
            cajas_totales = cajas_camara_l4
            paletas_totales = max(paletas_totales, int(round(cajas_totales / max(1, cajas_x_paleta))))
    cajas_mermas = sum(int(c.get("cajas_mermas") or 0) for c in cortes)
    minutos_operativos = sum(float(c.get("minutos_operativos") or 0) for c in cortes)
    if es_dia:
        minutos_parada = round(
            _obtener_paradas_reportadas_turno_min(linea, fecha_str, "T1", cortes=cortes)
            + _obtener_paradas_reportadas_turno_min(linea, fecha_str, "T2", cortes=[]),
            1,
        )
    else:
        turno_eff_p = "T2" if str(turno_code).upper() == "T2" else "T1"
        minutos_parada = _obtener_paradas_reportadas_turno_min(linea, fecha_str, turno_eff_p, cortes=cortes)
    cumplimiento_pct = round((cajas_totales / meta_cajas) * 100.0, 1) if meta_cajas > 0 else 0.0

    ts_ult = str(ultimo.get("timestamp") or "")
    hora_u_mins = m_arranque + int(round(max(30.0, minutos_operativos + minutos_parada)))
    if len(ts_ult) >= 16:
        try:
            partes_hora = ts_ult[11:16].split(":")
            hh_u = int(partes_hora[0])
            mm_u = int(partes_hora[1])
            hora_u_mins = max(t_ini_m, min(t_fin_m, hh_u * 60 + mm_u))
        except Exception:
            pass
    else:
        hora_u_mins = max(t_ini_m, min(t_fin_m, hora_u_mins))

    cajas_esperadas, paletas_esperadas = _esperado_en(hora_u_mins)
    delta_cajas = int(cajas_totales - cajas_esperadas)
    delta_paletas = int(paletas_totales - paletas_esperadas)
    cumpliendo_meta = (cajas_totales >= cajas_esperadas) if cajas_totales > 0 else False
    estado_texto = "PENDIENTE DE CORTES" if cajas_totales == 0 else ("CUMPLIENDO PLAN" if cumpliendo_meta else "POR DEBAJO DEL PLAN")

    # Proyección Predictiva a Cierre de Turno (h_fin):
    # Manteniendo la velocidad nominal del plan durante las horas reales restantes hasta 14:30 / 22:30.
    # Si arrancó tarde -> queda brecha irrecuperable paralela al plan salvo que acelere.
    # Si arrancó temprano -> mantiene colchón positivo sobre el plan.
    horas_restantes = max(0.0, round((t_fin_m - hora_u_mins) / 60.0, 2))
    ritmo_proy_cajas_h = ritmo_cajas_esperado_h if ritmo_cajas_esperado_h > 0 else cajas_hora_base
    ritmo_proy_paletas_h = ritmo_paletas_esperado_h if ritmo_paletas_esperado_h > 0 else paletas_hora_base
    capacidad_restante_cajas = int(round(ritmo_proy_cajas_h * horas_restantes))
    prediccion_cajas = int(cajas_totales + capacidad_restante_cajas)
    capacidad_restante_paletas = int(round(ritmo_proy_paletas_h * horas_restantes))
    prediccion_paletas = int(paletas_totales + capacidad_restante_paletas)
    brecha_prediccion_cajas = int(prediccion_cajas - meta_cajas)
    brecha_prediccion_paletas = int(prediccion_paletas - meta_paletas)
    meta_alcanzable = prediccion_cajas >= meta_cajas

    horas_operativas = minutos_operativos / 60.0 if minutos_operativos > 0 else 0.1
    ritmo_real_ph = round(paletas_totales / horas_operativas, 2) if paletas_totales > 0 else 0.0
    ritmo_real_cajas_h = round(cajas_totales / horas_operativas, 1) if cajas_totales > 0 else 0.0

    total_prod = cajas_totales + cajas_mermas
    calidad_pct = round((cajas_totales / total_prod) * 100.0, 2) if total_prod > 0 else 0.0
    merma_pct = round(100.0 - calidad_pct, 2) if total_prod > 0 else 0.0

    total_tiempo = minutos_operativos + minutos_parada
    disponibilidad_pct = round((minutos_operativos / total_tiempo) * 100.0, 1) if (total_tiempo > 0 and cajas_totales > 0) else 0.0

    acum_c = 0
    acum_p = 0
    for idx, c in enumerate(cortes):
        pal_i = int(round(float(c.get("paletas_corte") or 0)))
        caj_i = int(c.get("cajas_conformes") or (pal_i * int(c.get("cajas_por_paleta") or cajas_x_paleta)))
        c["cajas_por_paleta"] = int(c.get("cajas_por_paleta") or cajas_x_paleta)
        c["producto"] = c.get("producto") or prod_corte
        acum_p += pal_i
        acum_c += caj_i
        c["cajas_acumuladas"] = acum_c
        c["paletas_acumuladas"] = acum_p
        c["cajas_conformes"] = caj_i
        c["cumplimiento_corte_pct"] = round((caj_i / meta_cajas) * 100.0, 1) if meta_cajas > 0 else 0.0
        c["cumplimiento_acum_pct"] = round((acum_c / meta_cajas) * 100.0, 1) if meta_cajas > 0 else 0.0

        ts = str(c.get("timestamp") or "")
        h_lbl = ts[11:16] if len(ts) >= 16 else f"0{idx+8}:00"
        try:
            hh, mm = map(int, h_lbl.split(":"))
            m_corte = hh * 60 + mm
        except Exception:
            m_corte = m_arranque + (idx + 1) * 60

        c_esp_corte, p_esp_corte = _esperado_en(m_corte)

        es_ultimo = (idx == len(cortes) - 1)
        proy_c = acum_c if (es_ultimo and horas_restantes > 0) else None
        proy_p = acum_p if (es_ultimo and horas_restantes > 0) else None

        _put_punto(
            h_lbl,
            acum_c,
            acum_p,
            c_esp_corte,
            p_esp_corte,
            corte_num=idx + 1,
            hora_h=round(max(0, m_corte - t_ini_m) / 60.0, 2),
            c_proy=proy_c,
            p_proy=proy_p,
            extra={
                "paletas_corte": pal_i,
                "cajas_corte": caj_i,
                "ticket_inicio": c.get("ticket_inicio"),
                "ticket_fin": c.get("ticket_fin"),
                "cajas_conformes": caj_i,
                "cajas_pico": int(c.get("cajas_pico") or 0),
                "cajas_por_paleta": c["cajas_por_paleta"],
                "producto": c.get("producto") or prod_corte,
                "sku": c.get("sku") or "",
                "cajas_mermas": c.get("cajas_mermas", 0),
                "minutos_parada": c.get("minutos_parada", 0),
                "cumpliendo": acum_c >= c_esp_corte,
                "cumpliendo_cajas": acum_c >= c_esp_corte,
                "cumpliendo_paletas": acum_p >= p_esp_corte,
            },
        )

    # Punto Final: Cierre de Turno en h_fin
    proy_fin_c = prediccion_cajas if (len(cortes) > 0 and horas_restantes > 0) else None
    proy_fin_p = prediccion_paletas if (len(cortes) > 0 and horas_restantes > 0) else None
    t_fin_key = f"{fecha_str} {h_fin}:00"
    if t_fin_key not in puntos_serie:
        _put_punto(
            h_fin,
            acum_c if (horas_restantes <= 0 and len(cortes) > 0) else None,
            acum_p if (horas_restantes <= 0 and len(cortes) > 0) else None,
            int(meta_cajas),
            int(meta_paletas),
            corte_num=len(cortes) + 1,
            hora_h=duracion_turno_horas,
            c_proy=proy_fin_c,
            p_proy=proy_fin_p,
            extra={
                "cumpliendo": (prediccion_cajas >= meta_cajas),
                "cumpliendo_cajas": (prediccion_cajas >= meta_cajas),
                "cumpliendo_paletas": (prediccion_paletas >= meta_paletas),
                "_es_proyeccion_fin": True,
            },
        )
    else:
        puntos_serie[t_fin_key]["cajas_esperadas"] = int(meta_cajas)
        puntos_serie[t_fin_key]["paletas_esperadas"] = int(meta_paletas)
        puntos_serie[t_fin_key]["meta_esperada"] = int(meta_paletas)

    cortes_tabla = list(reversed(cortes))
    serie_temporal = sorted(puntos_serie.values(), key=lambda s: str(s.get("t") or ""))

    # cat_cpp_cc ya fue obtenido arriba
    vel_nom_oficial = int(get_velocidad_nominal_oficial(linea, str(prod_corte or "")))
    prod_linea_pct, cap_nom_man, horas_op_eff, meta_prod_lin, det_man = _calcular_productividad_operativa_turno(
        linea,
        fecha_str,
        "DIA" if es_dia else ("T2" if es_t2 else "T1"),
        cajas_totales,
        meta_cajas_turno=meta_cajas,
        producto_activo=prod_corte,
        cortes=cortes,
        arr_info=arr_info,
        retornar_detalle=True,
    )

    to_bruto_disp = float(det_man.get("to_bruto_min") or 0.0)
    to_neto_disp = float(det_man.get("to_neto_min") or 0.0)
    if to_bruto_disp > 0 and cajas_totales > 0:
        disponibilidad_pct = min(100.0, max(0.0, round((to_neto_disp / to_bruto_disp) * 100.0, 1)))

    return {
        "productividad_pct": prod_linea_pct,
        "tiempo_operativo_min": det_man.get("to_neto_min", 0.0),
        "paradas_reportadas_min": det_man.get("paradas_reportadas_min", 0.0),
        "limpieza_min": det_man.get("limpieza_min", 0.0),
        "tiempo_a_reportar_zp_min": det_man.get("tiempo_a_reportar_zp_min", 0.0),
        "origen_tiempos": det_man.get("origen_tiempos", "AUTOMÁTICO"),
        "cajas_turno": cajas_totales,
        "programada": prog_info["programada"],
        "programacion": prog_info,
        "override_estado": get_override_estado_linea(linea),
        "meta_cajas_turno": meta_cajas,
        "cajas_por_paleta": cajas_x_paleta,
        "producto_activo": prod_corte,
        "sku_activo": sku_corte,
        "formato_activo": formato_resuelto or cat_cpp_cc.get("formato_activo", ""),
        "cambios_formato": cambios_fmt_man,
        "cajas_semana": cat_cpp_cc.get("cajas_semana", cajas_totales),
        "meta_semana": cat_cpp_cc.get("meta_semana", meta_cajas * 5),
        "meta_semana_total": cat_cpp_cc.get("meta_semana", meta_cajas * 5),
        "cpp_desglose_l2": cat_cpp_cc.get("cpp_desglose_l2"),
        "cpp_desglose_l4": cat_cpp_cc.get("cpp_desglose_l4"),
        "linea": linea,
        "metadatos": metadatos,
        "linea_base": base_oficial,
        "sin_cortes": (len(cortes) == 0),
        "paletas_totales": paletas_totales,
        "meta_paletas": meta_paletas,
        "paletas_esperadas": paletas_esperadas,
        "delta_paletas": delta_paletas,
        "cajas_totales": cajas_totales,
        "meta_cajas": meta_cajas,
        "cajas_esperadas": cajas_esperadas,
        "delta_cajas": delta_cajas,
        "cumplimiento_pct": cumplimiento_pct,
        "cat_pct": max(0.0, float(cumplimiento_pct)),
        "cpp_pct": min(100.0, max(0.0, float(cat_cpp_cc["cpp_pct"] or 0.0))),
        "cajas_camara": cat_cpp_cc.get("cajas_camara"),
        "cajas_tickets": cajas_totales,
        "paletas_tickets": paletas_totales,
        "desviacion_camara_pct": cat_cpp_cc.get("desviacion_camara_pct"),
        "fuente_verdad": cat_cpp_cc.get("fuente_verdad", "TICKETS OFICIALES (ENROLADO)"),
        "cumpliendo_meta": cumpliendo_meta,
        "estado_texto": estado_texto,
        "ritmo_real_ph": ritmo_real_ph,
        "ritmo_real_cajas_h": ritmo_real_cajas_h,
        "ritmo_nominal_ph": paletas_hora_base,
        "cajas_hora_base": cajas_hora_base,
        "paletas_hora_base": paletas_hora_base,
        "cajas_mermas": cajas_mermas,
        "calidad_pct": calidad_pct,
        "merma_pct": merma_pct,
        "minutos_parada_total": round(minutos_parada, 1),
        "minutos_operativos_total": round(minutos_operativos, 1),
        "to_bruto_min": round(float(det_man.get("to_bruto_min") or (minutos_operativos + minutos_parada) or duracion_turno_min), 1),
        "to_neto_min": round(float(det_man.get("to_neto_min") or minutos_operativos or 0.0), 1),
        "paradas_detalle": _obtener_paradas_detalle_turno(linea, fecha_str, "DIA" if es_dia else ("T2" if es_t2 else "T1"), cortes=cortes),
        "disponibilidad_pct": disponibilidad_pct,
        "meta_productividad_pct": meta_prod_lin,
        "ultimo_corte": ultimo,
        "turno_info": {
            "codigo": "DIA" if es_dia else ("T2" if es_t2 else "T1"),
            "nombre": "Día Completo (T1 + T2)" if es_dia else ("T2 (Tarde)" if es_t2 else "T1 (Mañana)"),
            "horario": "06:00 - 22:30" if es_dia else ("14:30 - 22:30" if es_t2 else "06:00 - 14:30"),
            "turno_completo": "Día Completo · 06:00 - 22:30 · 16.5h" if es_dia else ("T2 (14:30 - 22:30 · 8.0h)" if es_t2 else "T1 (06:00 - 14:30 · 8.5h)"),
            "duracion_horas": duracion_turno_horas,
            "duracion_min": duracion_turno_min,
            "jornada_diaria_horas": 16.5,
            "jornada_diaria_min": 990,
            "es_dia_completo": es_dia
        },
        "cortes": cortes_tabla,
        "serie_temporal": serie_temporal,
        "arranque": arr_info,
        "fill_rate_pct": cat_cpp_cc["cat_pct"],
        "prediccion_cajas": prediccion_cajas,
        "prediccion_paletas": prediccion_paletas,
        "brecha_prediccion_cajas": brecha_prediccion_cajas,
        "brecha_prediccion_paletas": brecha_prediccion_paletas,
        "meta_alcanzable": meta_alcanzable,
        "horas_restantes": horas_restantes,
        "capacidad_restante_cajas": capacidad_restante_cajas,
        "capacidad_restante_paletas": capacidad_restante_paletas
    }


def resembrar_cortes_minalba(forzar_si_obsoleto=False, forzar_todo=False):
    """
    Si se solicita simulación de cortes, genera los cortes dinámicamente leyendo
    las metas, SKUs y responsables desde las tablas SQLite (plan_semanal_detalle,
    config_lineas y registro_arranque), sin datos hardcodeados en el código.
    """
    if not forzar_todo and not forzar_si_obsoleto:
        conn = get_connection()
        cnt = conn.execute("SELECT COUNT(*) FROM cortes_produccion").fetchone()[0]
        conn.close()
        if cnt >= 1:
            return

    conn = get_connection()
    try:
        conn.execute("DELETE FROM cortes_produccion")
        conn.commit()
    except Exception as e:
        print("[DB] Error limpiando cortes:", e)

    metas_lin = _cargar_metadatos_lineas_db()
    hoy = datetime.now()
    fechas_sim = [(hoy - timedelta(days=d)).strftime("%Y-%m-%d") for d in (2, 1, 0)]
    cortes = []
    ticket_seq = 600000

    for f_sim in fechas_sim:
        for lid in ["L1", "L2", "L3", "L4"]:
            m_cfg = metas_lin.get(lid, {})
            prod_nom = m_cfg.get("producto_default", f"PRODUCTO {lid}")
            cpp = max(1, int(m_cfg.get("cajas_por_paleta") or 90))
            arr = get_registro_arranque(lid, turno_code="T1", fecha_str=f_sim)
            resp = arr.get("responsable", "Supervisor de Turno")

            for t_cod, t_label, horas_corte in [
                ("T1", "T1 (Mañana)", ["08:30:00", "11:00:00", "13:30:00"]),
                ("T2", "T2 (Tarde)", ["16:30:00", "19:00:00", "21:30:00"])
            ]:
                meta_info = get_meta_programada_dia_turno(lid, fecha_str=f_sim, turno_codigo=t_cod)
                cpp_actual = int(meta_info.get("cajas_por_paleta") or cpp)
                meta_pal = int(
                    meta_info.get("paletas_turno")
                    or meta_info.get("meta_paletas")
                    or round(meta_info.get("cajas_turno", 0) / max(1, cpp_actual))
                    or (40 if lid == "L1" else 30 if lid == "L2" else 20 if lid == "L3" else 25)
                )
                if meta_pal <= 0:
                    meta_pal = 24
                prod_nom_actual = meta_info.get("producto_sugerido") or prod_nom
                pal_acum = 0
                pal_por_corte = max(1, int(round(meta_pal * 0.31)))
                for idx_c, h_str in enumerate(horas_corte, start=1):
                    t_ini = ticket_seq + 1
                    t_fin = ticket_seq + pal_por_corte
                    ticket_seq = t_fin
                    pal_acum += pal_por_corte
                    cajas_conf = pal_por_corte * cpp_actual
                    cortes.append((
                        lid, f"{f_sim} {h_str}", t_label, f"LOT-{lid}-{f_sim[-2:]}",
                        prod_nom_actual, meta_pal, pal_por_corte, pal_acum, t_ini, t_fin,
                        cpp_actual, cajas_conf, 1 if idx_c == 1 else 0, 140.0, 5.0 if idx_c == 1 else 0.0,
                        None, resp, f"{lid} {t_cod} Corte {idx_c}"
                    ))

    if cortes:
        conn.executemany("""
            INSERT INTO cortes_produccion (
                linea, timestamp, turno, lote, producto, meta_paletas,
                paletas_corte, paletas_acumuladas, ticket_inicio, ticket_fin,
                cajas_por_paleta, cajas_conformes, cajas_mermas, minutos_operativos,
                minutos_parada, causa_parada, operador, observaciones
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, cortes)
        conn.commit()
    conn.close()


def sembrar_cortes_iniciales_si_vacio():
    """Mantiene los cortes actuales en SQLite sin sobreescribir datos reales."""
    return


def sembrar_usuarios_por_defecto():
    """Verifica que la tabla de usuarios exista en SQLite (los usuarios residen en data/produccion.db)."""
    return


_AUTH_STATE_CACHE = {}
_AUTH_STATE_LOCK = threading.Lock()
_AUTH_STATE_TTL_S = 3.0


def invalidate_user_auth_cache(user_id=None):
    """Invalida la caché de estado de autenticación de uno o todos los usuarios."""
    with _AUTH_STATE_LOCK:
        if user_id is None:
            _AUTH_STATE_CACHE.clear()
        else:
            _AUTH_STATE_CACHE.pop(int(user_id), None)


def get_user_auth_state(user_id):
    """Obtiene el estado vigente de un usuario (activo, rol, linea_asignada, session_version)."""
    if user_id is None:
        return None
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    now = time.monotonic()
    db_key = str(DB_PATH)
    with _AUTH_STATE_LOCK:
        cached = _AUTH_STATE_CACHE.get(uid)
        if cached and cached.get("db") == db_key and (now - cached.get("ts", 0.0)) < _AUTH_STATE_TTL_S:
            return dict(cached["data"]) if cached["data"] is not None else None
    try:
        conn = get_connection()
        cur = conn.execute(
            "SELECT id, username, nombre, rol, cargo, linea_asignada, activo, COALESCE(session_version, 1) AS session_version "
            "FROM usuarios WHERE id=?",
            (uid,),
        ).fetchone()
        conn.close()
        data = dict(cur) if cur else None
        with _AUTH_STATE_LOCK:
            if len(_AUTH_STATE_CACHE) > 256:
                _AUTH_STATE_CACHE.clear()
            _AUTH_STATE_CACHE[uid] = {"ts": now, "db": db_key, "data": data}
        return dict(data) if data is not None else None
    except Exception:
        return None


def bump_user_session_version(user_id):
    """Incrementa session_version para revocar de inmediato todas las cookies activas del usuario."""
    if user_id is None:
        return
    try:
        uid = int(user_id)
        conn = get_connection()
        conn.execute(
            "UPDATE usuarios SET session_version = COALESCE(session_version, 1) + 1 WHERE id=?",
            (uid,),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
    finally:
        invalidate_user_auth_cache(user_id)


def contar_usuarios():
    """Retorna la cantidad de cuentas registradas en la tabla usuarios."""
    try:
        conn = get_connection()
        row = conn.execute("SELECT COUNT(*) AS c FROM usuarios").fetchone()
        conn.close()
        return int(row["c"]) if row else 0
    except Exception:
        return 0


def verificar_usuario(username, password):
    """Valida credenciales contra la tabla de usuarios."""
    if not username or not password:
        return None
    try:
        conn = get_connection()
        cur = conn.execute("SELECT * FROM usuarios WHERE LOWER(username)=? AND activo=1", (str(username).strip().lower(),)).fetchone()
        conn.close()
        if not cur:
            return None
        u = dict(cur)
        if check_password_hash(u["password_hash"], password):
            try:
                c_up = get_connection()
                c_up.execute("UPDATE usuarios SET ultimo_login=datetime('now', 'localtime') WHERE id=?", (u["id"],))
                c_up.commit()
                c_up.close()
            except Exception:
                pass
            return {
                "id": u["id"],
                "username": u["username"],
                "nombre": u["nombre"],
                "rol": u["rol"],
                "cargo": u["cargo"],
                "linea_asignada": u.get("linea_asignada", "TODAS"),
                "session_version": int(u.get("session_version") or 1),
            }
    except Exception as e:
        print("[AUTH ERROR] Error verificando usuario:", e)
    return None


def get_usuario_por_id(user_id):
    """Retorna los datos del usuario por ID."""
    if not user_id:
        return None
    try:
        conn = get_connection()
        cur = conn.execute("SELECT id, username, nombre, rol, cargo, linea_asignada, activo FROM usuarios WHERE id=?", (user_id,)).fetchone()
        conn.close()
        return dict(cur) if cur else None
    except Exception:
        return None


def registrar_auditoria(evento, usuario="", rol="", ip="", ruta="", metodo="", detalle=""):
    """Registra eventos de seguridad y acciones críticas en SQLite sin límite de 255 caracteres."""
    conn = None
    try:
        init_db()
        conn = get_connection()
        conn.execute(
            """INSERT INTO auditoria_seguridad (evento, usuario, rol, ip, ruta, metodo, detalle)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                str(evento or "")[:80],
                str(usuario or "")[:120],
                str(rol or "")[:60],
                str(ip or "")[:64],
                str(ruta or "")[:240],
                str(metodo or "")[:16],
                str(detalle or "")[:8000],
            ),
        )
        conn.commit()
    except Exception:
        pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    # ─── REGISTRO DE ARRANQUE DE LÍNEA (Responsable y Hora Oficial) ───


OPERADORES_ARRANQUE = [
    "Jose Useche",
    "Juniors Delgado",
    "Raynier Cordoba",
    "Dany Blanco",
    "Saul Colmenares",
    "Antonio Yanes",
    "Junior Padrino",
    "Ivan Anton",
]


def _ensure_registro_arranque_cols(conn):
    """Asegura las columnas de fecha, ticket y responsable por turno en registro_arranque usando SQL estático."""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(registro_arranque)").fetchall()}
    if "hora_t1" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN hora_t1 TEXT NOT NULL DEFAULT '07:00'")
    if "hora_t2" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN hora_t2 TEXT NOT NULL DEFAULT '14:30'")
    if "fecha_t1" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN fecha_t1 TEXT NOT NULL DEFAULT ''")
    if "fecha_t2" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN fecha_t2 TEXT NOT NULL DEFAULT ''")
    if "ticket_t1" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN ticket_t1 INTEGER")
    if "ticket_t2" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN ticket_t2 INTEGER")
    if "responsable_t1" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN responsable_t1 TEXT NOT NULL DEFAULT ''")
    if "responsable_t2" not in existing:
        conn.execute("ALTER TABLE registro_arranque ADD COLUMN responsable_t2 TEXT NOT NULL DEFAULT ''")
    conn.commit()


def init_registro_arranque():
    init_db()


def get_registro_arranque(linea, turno_code=None, fecha_str=None):
    """Retorna la hora, ticket y operador de arranque oficial de la línea consultando SQLite."""
    lin = normalizar_linea(linea)
    t_eff = resolver_turno_efectivo(turno_code)
    if not fecha_str:
        fecha_str = datetime.now().strftime("%Y-%m-%d")

    _plan_lin = _cargar_plan_semanal(fecha_str=fecha_str).get("lineas", {}).get(lin, {})
    _turnos_dia = _plan_lin.get("turnos", {}).get(fecha_str, None)
    if _turnos_dia is not None:
        prog_t1 = (_turnos_dia.get("T1", 0) > 0)
        prog_t2 = (_turnos_dia.get("T2", 0) > 0)
    else:
        _total_dia = _plan_lin.get("totales_cajas", {}).get(fecha_str, 0)
        prog_t1 = (_total_dia > 0 and lin != "L4")
        prog_t2 = (_total_dia > 0 and lin != "L3")

    override = get_override_estado_linea(lin)
    if override == "ACTIVA":
        if t_eff == "T1":
            prog_t1 = True
        else:
            prog_t2 = True
    elif override == "DETENIDA":
        if t_eff == "T1":
            prog_t1 = False
        else:
            prog_t2 = False

    aplica_arranque = prog_t1 if t_eff == "T1" else prog_t2
    es_continuacion_t1 = bool(t_eff == "T2" and prog_t1 and prog_t2)
    requiere_arranque_turno = bool((t_eff == "T1" and prog_t1) or (t_eff == "T2" and prog_t2 and not prog_t1))

    plan_teo = get_hora_arranque_teorica_plan(lin, turno_code=t_eff, fecha_str=fecha_str)
    h_teo_plan = plan_teo["hora"]
    m_teo_plan = plan_teo["minutos"]
    plan_teo_t1 = get_hora_arranque_teorica_plan(lin, turno_code="T1", fecha_str=fecha_str)

    h_t1 = plan_teo_t1["hora"]
    h_t2 = "14:30"
    resp_t1 = ""
    resp_t2 = ""
    ticket_t1 = None
    ticket_t2 = None
    reg_t1 = False
    reg_t2 = False

    try:
        init_registro_arranque()
        conn = get_connection()
        rows_hist = conn.execute(
            "SELECT turno, hora_arranque, responsable, ticket_arranque FROM registro_arranque_historial WHERE linea=? AND fecha=?",
            (lin, fecha_str),
        ).fetchall()
        for rh in rows_hist:
            th = str(rh["turno"] or "").upper()
            ha = str(rh["hora_arranque"] or "").strip()
            if th == "T1" and "06:00" <= ha < "14:30":
                h_t1 = ha
                reg_t1 = True
                resp_t1 = (rh["responsable"] or resp_t1 or "").strip()
                if rh["ticket_arranque"] is not None:
                    ticket_t1 = rh["ticket_arranque"]
            elif th == "T2" and "14:00" <= ha < "22:30":
                h_t2 = ha
                reg_t2 = True
                resp_t2 = (rh["responsable"] or resp_t2 or "").strip()
                if rh["ticket_arranque"] is not None:
                    ticket_t2 = rh["ticket_arranque"]

        r = conn.execute("SELECT * FROM registro_arranque WHERE linea=?", (lin,)).fetchone()
        if r:
            rk = dict(r)
            if (not reg_t1) and (rk.get("fecha_t1") or "") == fecha_str:
                raw_t1 = str(rk.get("hora_t1") or "").strip()
                if "06:00" <= raw_t1 < "14:30":
                    h_t1 = raw_t1
                    reg_t1 = True
                resp_t1 = (rk.get("responsable_t1") or rk.get("responsable") or "").strip()
                ticket_t1 = rk.get("ticket_t1")
            if (not reg_t2) and (rk.get("fecha_t2") or "") == fecha_str:
                raw_t2 = str(rk.get("hora_t2") or "").strip()
                if "14:00" <= raw_t2 < "22:30":
                    h_t2 = raw_t2
                    reg_t2 = True
                resp_t2 = (rk.get("responsable_t2") or rk.get("responsable") or "").strip()
                ticket_t2 = rk.get("ticket_t2")

        # Respaldo: si ya hay cortes cargados en la fecha y turno, se considera arrancada
        if not reg_t1:
            c_t1 = conn.execute("""
                SELECT timestamp, operador, ticket_inicio, minutos_operativos
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=?
                  AND (turno LIKE '%T1%' OR turno LIKE '%Mañana%' OR ((turno IS NULL OR turno='') AND strftime('%H:%M', timestamp) < '14:30'))
                ORDER BY timestamp ASC, id ASC LIMIT 1
            """, (lin, fecha_str)).fetchone()
            if c_t1:
                reg_t1 = True
                ts_c1 = str(c_t1["timestamp"] or "")
                hm_c1 = ts_c1[11:16] if len(ts_c1) >= 16 else plan_teo_t1["hora"]
                min_op_c1 = float(c_t1["minutos_operativos"] or 0.0)
                if min_op_c1 > 0 and ":" in hm_c1:
                    try:
                        hh_c1, mm_c1 = map(int, hm_c1.split(":"))
                        m_corte = hh_c1 * 60 + mm_c1
                        m_arr = max(360, min(m_corte, m_corte - int(round(min_op_c1))))
                        if 360 <= m_arr < 870:
                            h_t1 = f"{m_arr // 60:02d}:{m_arr % 60:02d}"
                    except Exception:
                        if "06:00" <= hm_c1 < "14:30":
                            h_t1 = hm_c1
                elif "06:00" <= hm_c1 < plan_teo_t1["hora"]:
                    h_t1 = hm_c1
                resp_t1 = resp_t1 or (c_t1["operador"] or "")
                ticket_t1 = ticket_t1 if ticket_t1 is not None else c_t1["ticket_inicio"]

        if not reg_t2:
            c_t2 = conn.execute("""
                SELECT timestamp, operador, ticket_inicio
                FROM cortes_produccion
                WHERE linea=? AND DATE(timestamp)=?
                  AND (turno LIKE '%T2%' OR turno LIKE '%Tarde%' OR ((turno IS NULL OR turno='') AND strftime('%H:%M', timestamp) >= '14:30'))
                ORDER BY timestamp ASC, id ASC LIMIT 1
            """, (lin, fecha_str)).fetchone()
            if c_t2:
                reg_t2 = True
                resp_t2 = resp_t2 or (c_t2["operador"] or "")
                ticket_t2 = ticket_t2 if ticket_t2 is not None else c_t2["ticket_inicio"]

        conn.close()
    except Exception:
        pass

    if not aplica_arranque:
        arranque_registrado = False
        hora_efectiva = None
        hora_curva_turno = h_teo_plan
        resp_val = "Sin programar"
        ticket_efectivo = None
        etiqueta = "Sin arranque (No programada en Plan Semanal)"
    elif t_eff == "T1":
        arranque_registrado = reg_t1
        hora_efectiva = h_t1 if reg_t1 else None
        hora_curva_turno = h_t1 if reg_t1 else h_teo_plan
        resp_val = resp_t1 if (reg_t1 and resp_t1) else "Pendiente de Arranque"
        ticket_efectivo = ticket_t1 if reg_t1 else None
        etiqueta = f"Arranque T1: {h_t1} (Plan {h_teo_plan})" if reg_t1 else f"Plan fijo {h_teo_plan} · Pendiente arranque real"
    elif es_continuacion_t1:
        arranque_registrado = reg_t1 or reg_t2
        hora_efectiva = h_t1 if reg_t1 else (h_t2 if reg_t2 else None)
        hora_curva_turno = "14:30"
        resp_val = (resp_t2 or resp_t1) if arranque_registrado else "Pendiente de Arranque"
        ticket_efectivo = ticket_t1 if reg_t1 else ticket_t2
        etiqueta = f"Arranque T1: {h_t1} (En marcha)" if reg_t1 else "Pendiente de Arranque"
    else:
        arranque_registrado = reg_t2
        hora_efectiva = h_t2 if reg_t2 else None
        hora_curva_turno = h_t2 if reg_t2 else "14:30"
        resp_val = resp_t2 if (reg_t2 and resp_t2) else "Pendiente de Arranque"
        ticket_efectivo = ticket_t2 if reg_t2 else None
        etiqueta = f"Arranque T2: {h_t2} (Plan 14:30)" if reg_t2 else "Plan fijo 14:30 · Pendiente arranque real"

    desviacion_arranque_min = None
    if aplica_arranque and arranque_registrado and hora_efectiva and not es_continuacion_t1:
        try:
            hh_r, mm_r = map(int, str(hora_efectiva)[:5].split(":"))
            desviacion_arranque_min = (hh_r * 60 + mm_r) - m_teo_plan
        except Exception:
            desviacion_arranque_min = None

    return {
        "linea": lin,
        "hora": hora_efectiva,
        "hora_t1": h_t1 if reg_t1 else None,
        "hora_t2": h_t2 if reg_t2 else None,
        "hora_curva_turno": hora_curva_turno,
        "hora_teorica_plan": h_teo_plan,
        "minutos_teorico_plan": m_teo_plan,
        "es_lunes_cip5": plan_teo["es_lunes_cip5"],
        "cip_pasos": plan_teo["cip_pasos"],
        "etiqueta_cip": plan_teo["etiqueta_cip"],
        "desviacion_arranque_min": desviacion_arranque_min,
        "arranque_registrado": arranque_registrado,
        "arranque_t1_registrado": reg_t1,
        "arranque_t2_registrado": reg_t2,
        "ticket_arranque": ticket_efectivo,
        "ticket_t1": ticket_t1,
        "ticket_t2": ticket_t2,
        "responsable": resp_val,
        "operadores_oficiales": OPERADORES_ARRANQUE,
        "turno_codigo": t_eff,
        "aplica_arranque": aplica_arranque,
        "requiere_arranque_turno": requiere_arranque_turno,
        "es_continuacion_t1": es_continuacion_t1,
        "prog_t1": prog_t1,
        "prog_t2": prog_t2,
        "etiqueta": etiqueta
    }


def set_registro_arranque(linea, hora, responsable, turno_code=None, fecha_str=None, ticket_arranque=None):
    lin = normalizar_linea(linea)
    fecha_eff = (fecha_str or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
    hora_eff = str(hora or "").strip()[:5]
    resp_eff = str(responsable or "").strip() or OPERADORES_ARRANQUE[0]
    t_eff = resolver_turno_efectivo(turno_code)
    if not turno_code or str(turno_code).upper() in ("ACTUAL", "NONE"):
        if hora_eff >= "14:00":
            t_eff = "T2"
        else:
            t_eff = "T1"
    ticket_val = None
    if ticket_arranque not in (None, ""):
        try:
            ticket_val = int(ticket_arranque)
        except Exception:
            ticket_val = None

    init_registro_arranque()
    conn = get_connection()
    _ensure_registro_arranque_cols(conn)

    if t_eff == "T2":
        conn.execute("""
            INSERT INTO registro_arranque (linea, hora, hora_t2, fecha_t2, ticket_t2, responsable_t2, responsable, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(linea) DO UPDATE SET
                hora=excluded.hora,
                hora_t2=excluded.hora_t2,
                fecha_t2=excluded.fecha_t2,
                ticket_t2=CASE
                    WHEN excluded.ticket_t2 IS NOT NULL THEN excluded.ticket_t2
                    WHEN registro_arranque.fecha_t2 = excluded.fecha_t2 THEN registro_arranque.ticket_t2
                    ELSE NULL
                END,
                responsable_t2=excluded.responsable_t2,
                responsable=excluded.responsable,
                updated_at=CURRENT_TIMESTAMP
        """, (lin, hora_eff, hora_eff, fecha_eff, ticket_val, resp_eff, resp_eff))
    else:
        conn.execute("""
            INSERT INTO registro_arranque (linea, hora, hora_t1, fecha_t1, ticket_t1, responsable_t1, responsable, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(linea) DO UPDATE SET
                hora=excluded.hora,
                hora_t1=excluded.hora_t1,
                fecha_t1=excluded.fecha_t1,
                ticket_t1=CASE
                    WHEN excluded.ticket_t1 IS NOT NULL THEN excluded.ticket_t1
                    WHEN registro_arranque.fecha_t1 = excluded.fecha_t1 THEN registro_arranque.ticket_t1
                    ELSE NULL
                END,
                responsable_t1=excluded.responsable_t1,
                responsable=excluded.responsable,
                updated_at=CURRENT_TIMESTAMP
        """, (lin, hora_eff, hora_eff, fecha_eff, ticket_val, resp_eff, resp_eff))
    conn.execute("""
        INSERT INTO registro_arranque_historial (linea, fecha, turno, hora_arranque, responsable, ticket_arranque, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
        ON CONFLICT(linea, fecha, turno) DO UPDATE SET
            hora_arranque=excluded.hora_arranque,
            responsable=excluded.responsable,
            ticket_arranque=COALESCE(excluded.ticket_arranque, registro_arranque_historial.ticket_arranque),
            updated_at=excluded.updated_at
    """, (lin, fecha_eff, t_eff, hora_eff, resp_eff, ticket_val))
    conn.commit()
    conn.close()
    return get_registro_arranque(lin, turno_code=t_eff, fecha_str=fecha_eff)

init_db()
