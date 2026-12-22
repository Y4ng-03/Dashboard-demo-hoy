"""
admin_usuarios.py — Gestión local de cuentas y contraseñas del Dashboard 4.0 (se ejecuta en el servidor).

Uso (desde la carpeta del proyecto):
    python app/admin_usuarios.py listar
    python app/admin_usuarios.py crear <usuario> <rol> "<Nombre Visible>" [TODAS|L1|L2|L3|L4]
    python app/admin_usuarios.py clave <usuario>      (pide la nueva contraseña sin mostrarla)
"""
import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from werkzeug.security import generate_password_hash
from db import get_connection, init_db
from seguridad import validar_password_segura

ROLES_VALIDOS = {"admin", "gerencia", "supervisor", "operador", "envolvedora"}
LINEAS_VALIDAS = {"TODAS", "L1", "L2", "L3", "L4"}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("listar", "crear", "clave"):
        print(__doc__)
        return 1
    init_db()
    conn = get_connection()
    cmd = sys.argv[1]

    if cmd == "listar":
        for r in conn.execute("SELECT id, username, rol, linea_asignada, cargo, activo FROM usuarios ORDER BY id"):
            print(f"{r['id']:>3}  {r['username']:<14} rol={r['rol']:<11} linea={r['linea_asignada']:<6} activo={r['activo']}  {r['cargo'] or ''}")
        conn.close()
        return 0

    if cmd == "crear":
        if len(sys.argv) < 5:
            print('Uso: python app/admin_usuarios.py crear <usuario> <rol> "<Nombre Visible>" [TODAS|L1|L2|L3|L4]')
            conn.close()
            return 1
        usuario = sys.argv[2].strip().lower()
        rol = sys.argv[3].strip().lower()
        nombre = sys.argv[4].strip()
        linea = (sys.argv[5].strip().upper() if len(sys.argv) > 5 else "TODAS")
        if rol not in ROLES_VALIDOS:
            print(f"Rol inválido '{rol}'. Permitidos: {', '.join(sorted(ROLES_VALIDOS))}.")
            conn.close()
            return 1
        if linea not in LINEAS_VALIDAS:
            print(f"Línea inválida '{linea}'. Permitidas: {', '.join(sorted(LINEAS_VALIDAS))}.")
            conn.close()
            return 1
        p1 = getpass.getpass("Contraseña inicial: ")
        p2 = getpass.getpass("Repita la contraseña: ")
        if p1 != p2:
            print("Las contraseñas no coinciden.")
            conn.close()
            return 1
        ok, msg = validar_password_segura(p1, username=usuario, rol=rol)
        if not ok:
            print(msg)
            conn.close()
            return 1
        conn.execute(
            "INSERT INTO usuarios (username, password_hash, nombre, rol, cargo, linea_asignada, activo, session_version) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, 1)",
            (usuario, generate_password_hash(p1, method="scrypt"), nombre, rol, rol.title(), linea),
        )
        conn.commit()
        conn.close()
        print(f"Usuario '{usuario}' ({rol}, {linea}) creado.")
        return 0

    if len(sys.argv) < 3:
        print("Falta el nombre de usuario.")
        conn.close()
        return 1
    usuario = sys.argv[2].strip().lower()
    row = conn.execute("SELECT id, rol FROM usuarios WHERE LOWER(username)=?", (usuario,)).fetchone()
    if not row:
        print(f"El usuario '{usuario}' no existe.")
        conn.close()
        return 1
    p1 = getpass.getpass("Nueva contraseña: ")
    p2 = getpass.getpass("Repita la contraseña: ")
    if p1 != p2:
        print("Las contraseñas no coinciden.")
        conn.close()
        return 1
    ok, msg = validar_password_segura(p1, username=usuario, rol=row["rol"])
    if not ok:
        print(msg)
        conn.close()
        return 1
    conn.execute(
        "UPDATE usuarios SET password_hash=?, session_version=COALESCE(session_version, 1) + 1 WHERE id=?",
        (generate_password_hash(p1, method="scrypt"), row["id"]),
    )
    conn.commit()
    conn.close()
    print(f"Contraseña de '{usuario}' actualizada y sesiones previas revocadas.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
