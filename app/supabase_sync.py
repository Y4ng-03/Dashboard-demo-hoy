"""
supabase_sync.py — Persistencia automática de produccion.db en Supabase Storage.
Solo usa biblioteca estándar de Python (sin dependencias externas).
"""

import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

_upload_lock = threading.Lock()
_debounce_lock = threading.Lock()
_debounce_timer = None


def _cfg():
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = os.environ.get("SUPABASE_KEY", "").strip()
    bucket = os.environ.get("SUPABASE_BUCKET", "db-backup").strip() or "db-backup"
    obj = os.environ.get("SUPABASE_DB_FILE", "produccion.db").strip() or "produccion.db"
    return url, key, bucket, obj


def supabase_habilitado() -> bool:
    url, key, _, _ = _cfg()
    return bool(url and key)


def resolver_ruta_db_activa() -> Path:
    """Replica exactamente la lógica de db._resolver_db_path() para restaurar antes de importar db."""
    env_path = os.environ.get("MINALBA_DB_PATH", "").strip()
    if env_path:
        p = Path(env_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        persist_dir = base / "DashboardMinalba"
    else:
        persist_dir = Path.home() / ".local" / "share" / "DashboardMinalba"
    persist_dir.mkdir(parents=True, exist_ok=True)
    return persist_dir / "produccion.db"


def restaurar_db_desde_supabase(db_path: Path | None = None) -> bool:
    """Descarga produccion.db desde Supabase Storage antes de abrir SQLite."""
    if not supabase_habilitado():
        return False

    url, key, bucket, obj = _cfg()
    target = Path(db_path) if db_path else resolver_ruta_db_activa()
    target.parent.mkdir(parents=True, exist_ok=True)

    download_url = f"{url}/storage/v1/object/authenticated/{bucket}/{obj}"
    req = urllib.request.Request(
        download_url,
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        if not data or not data.startswith(b"SQLite format 3\x00"):
            print("[SUPABASE-SYNC] El archivo descargado no es un SQLite válido; se ignora.")
            return False

        tmp = target.with_suffix(".db.restore_tmp")
        tmp.write_bytes(data)
        for ext in ("-wal", "-shm"):
            side = Path(str(target) + ext)
            if side.exists():
                try:
                    side.unlink()
                except Exception:
                    pass
        os.replace(str(tmp), str(target))
        print(f"[SUPABASE-SYNC] BD restaurada desde Supabase ({len(data)} bytes) -> {target}")
        return True
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            print("[SUPABASE-SYNC] Sin respaldo previo en Supabase; se usará la BD inicial del repo.")
        else:
            print(f"[SUPABASE-SYNC] Error HTTP {e.code} restaurando BD: {e.read().decode('utf-8', 'ignore')[:200]}")
        return False
    except Exception as e:
        print(f"[SUPABASE-SYNC] Error restaurando BD desde Supabase: {e}")
        return False


def subir_db_a_supabase(db_path: Path | None = None) -> bool:
    """Toma un snapshot consistente (Online Backup API) de SQLite y lo sube a Supabase Storage."""
    if not supabase_habilitado():
        return False

    url, key, bucket, obj = _cfg()
    src_path = Path(db_path) if db_path else resolver_ruta_db_activa()
    if not src_path.exists():
        return False

    with _upload_lock:
        tmp_snap = Path(tempfile.gettempdir()) / "produccion_supabase_sync.db"
        try:
            if tmp_snap.exists():
                tmp_snap.unlink()
            src_con = sqlite3.connect(str(src_path), timeout=15.0)
            dst_con = sqlite3.connect(str(tmp_snap), timeout=15.0)
            try:
                src_con.backup(dst_con)
            finally:
                dst_con.close()
                src_con.close()

            payload = tmp_snap.read_bytes()
            if not payload.startswith(b"SQLite format 3\x00"):
                return False

            upload_url = f"{url}/storage/v1/object/{bucket}/{obj}"
            req = urllib.request.Request(
                upload_url,
                data=payload,
                headers={
                    "apikey": key,
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/octet-stream",
                    "x-upsert": "true",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                if 200 <= resp.status < 300:
                    print(f"[SUPABASE-SYNC] Respaldo subido OK ({len(payload)} bytes)")
                    return True
            return False
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")[:250]
            except Exception:
                pass
            print(f"[SUPABASE-SYNC] Error HTTP {e.code} subiendo BD: {body}")
            return False
        except Exception as e:
            print(f"[SUPABASE-SYNC] Error subiendo BD: {e}")
            return False
        finally:
            try:
                if tmp_snap.exists():
                    tmp_snap.unlink()
            except Exception:
                pass


def programar_subida_supabase(db_path: Path | None = None, delay_seg: float = 2.0) -> None:
    """Programa una subida con debounce para no saturar si hay múltiples escrituras seguidas."""
    global _debounce_timer
    if not supabase_habilitado():
        return
    with _debounce_lock:
        if _debounce_timer is not None:
            _debounce_timer.cancel()
        _debounce_timer = threading.Timer(delay_seg, subir_db_a_supabase, kwargs={"db_path": db_path})
        _debounce_timer.daemon = True
        _debounce_timer.start()
