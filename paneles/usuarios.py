"""
Usuarios del panel (2026-10-22). Cada persona entra con su usuario y contraseña y
ve solo las secciones que se le dieron (casillas al crear el usuario).

  - La clave maestra (PANELES_TOKEN) sigue existiendo, solo para quien administra
    el servidor: ve todo. No se trata aquí; la maneja api_paneles.
  - Contraseñas: nunca se guardan; solo su hash scrypt con sal propia.
  - Sesión: un token aleatorio que se entrega UNA vez al entrar; en la base solo
    queda su SHA-256. Vence a las VIDA_SESION_HORAS y muere al desactivar al usuario.
  - Fuerza bruta: MAX_INTENTOS fallos seguidos bloquean la cuenta BLOQUEO_MINUTOS
    (además del límite por IP en api_paneles). El error es siempre el mismo, exista o
    no el usuario.

Los permisos se leen de la base en cada petición: quitar una casilla surte efecto
al instante, sin cerrar la sesión.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from datetime import datetime, timedelta

from . import db, tiempo

# Secciones del panel: clave -> texto que ve el administrador al marcar casillas.
SECCIONES: dict[str, str] = {
    "ventas": "Ventas",
    "incidencias": "Incidencias (bandeja, análisis, abandonos, casos)",
    "fidelizacion": "Fidelización (clientes, top compradores, bonos)",
    "sistema": "Sistema",
    "admin": "Administración (ciudades, pasarelas, botón de WhatsApp)",
    "usuarios": "Usuarios",
}
TODAS = frozenset(SECCIONES)

VIDA_SESION_HORAS = 12
MAX_INTENTOS = 5
BLOQUEO_MINUTOS = 15
CLAVE_MIN, CLAVE_MAX = 10, 128
_RE_USUARIO = re.compile(r"^[a-z0-9._-]{3,30}$")
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1

MENSAJE_INGRESO = "Usuario o clave incorrectos. Tras varios intentos fallidos la cuenta se bloquea unos minutos."


# --------------------------------------------------------------------------- #
# Contraseñas
# --------------------------------------------------------------------------- #
def _scrypt(clave: str, sal: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(clave.encode("utf-8"), salt=sal, n=n, r=r, p=p, dklen=32, maxmem=128 * 1024 * 1024)


def hash_clave(clave: str) -> str:
    sal = secrets.token_bytes(16)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${sal.hex()}${_scrypt(clave, sal, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P).hex()}"


def verificar_clave(clave: str, guardado: str) -> bool:
    try:
        esquema, n, r, p, sal, esperado = guardado.split("$")
        if esquema != "scrypt":
            return False
        calculado = _scrypt(clave, bytes.fromhex(sal), int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calculado, bytes.fromhex(esperado))


# Hash de relleno: al entrar con un usuario que no existe se gasta el mismo tiempo,
# para que la respuesta no delate qué usuarios existen.
_HASH_RELLENO = hash_clave("relleno-sin-uso-" + secrets.token_hex(8))


def validar_clave(clave: str, usuario: str = "") -> str:
    if not isinstance(clave, str) or not (CLAVE_MIN <= len(clave) <= CLAVE_MAX):
        raise ValueError(f"La contraseña debe tener entre {CLAVE_MIN} y {CLAVE_MAX} caracteres.")
    if clave.isdigit() or clave.lower() == usuario.lower():
        raise ValueError("La contraseña es muy fácil de adivinar: usa letras y números, y que no sea el usuario.")
    return clave


def validar_usuario(usuario: str) -> str:
    u = (usuario or "").strip().lower()
    if not _RE_USUARIO.match(u):
        raise ValueError("El usuario debe tener de 3 a 30 caracteres: letras, números, punto, guion o guion bajo.")
    return u


def validar_permisos(permisos) -> list[str]:
    if not isinstance(permisos, (list, tuple, set, frozenset)):
        raise ValueError("Marca al menos una sección.")
    desconocidos = [p for p in permisos if p not in TODAS]
    if desconocidos:
        raise ValueError("Sección desconocida: " + ", ".join(map(str, desconocidos)))
    limpios = sorted(set(permisos), key=list(SECCIONES).index)
    if not limpios:
        raise ValueError("Marca al menos una sección.")
    return limpios


# --------------------------------------------------------------------------- #
# Altas, cambios y lista
# --------------------------------------------------------------------------- #
def _publico(f) -> dict:
    return {"id": f["id"], "usuario": f["usuario"], "nombre": f["nombre"],
            "permisos": json.loads(f["permisos"]), "activo": bool(f["activo"]),
            "creado_en": f["creado_en"], "ultimo_ingreso": f["ultimo_ingreso"]}


def hay_usuarios() -> bool:
    return db.consultar_uno("SELECT 1 FROM usuario_panel LIMIT 1") is not None


def listar() -> list[dict]:
    return [_publico(f) for f in db.consultar(
        "SELECT id, usuario, nombre, permisos, activo, creado_en, ultimo_ingreso FROM usuario_panel ORDER BY usuario")]


def obtener(usuario_id: int) -> dict | None:
    f = db.consultar_uno(
        "SELECT id, usuario, nombre, permisos, activo, creado_en, ultimo_ingreso FROM usuario_panel WHERE id = ?",
        (usuario_id,))
    return None if f is None else _publico(f)


def crear(usuario: str, nombre: str, clave: str, permisos) -> int:
    usuario = validar_usuario(usuario)
    nombre = (nombre or "").strip()
    if not 2 <= len(nombre) <= 80:
        raise ValueError("Escribe el nombre de la persona (de 2 a 80 caracteres).")
    validar_clave(clave, usuario)
    permisos = validar_permisos(permisos)
    try:
        return db.escribir(
            "INSERT INTO usuario_panel (usuario, nombre, clave_hash, permisos, activo, creado_en) VALUES (?,?,?,?,1,?)",
            (usuario, nombre, hash_clave(clave), json.dumps(permisos), tiempo.ahora()))
    except sqlite3.IntegrityError as e:
        raise ValueError("Ese usuario ya existe.") from e


def actualizar(usuario_id: int, *, nombre: str | None = None, permisos=None,
               activo: bool | None = None, clave: str | None = None) -> bool:
    """Cambia solo lo que viene. Desactivar o cambiar la contraseña cierra sus sesiones."""
    actual = db.consultar_uno("SELECT usuario FROM usuario_panel WHERE id = ?", (usuario_id,))
    if actual is None:
        return False
    cambios, params = [], []
    if nombre is not None:
        nombre = nombre.strip()
        if not 2 <= len(nombre) <= 80:
            raise ValueError("Escribe el nombre de la persona (de 2 a 80 caracteres).")
        cambios.append("nombre = ?"); params.append(nombre)
    if permisos is not None:
        cambios.append("permisos = ?"); params.append(json.dumps(validar_permisos(permisos)))
    if activo is not None:
        cambios.append("activo = ?"); params.append(1 if activo else 0)
        if activo:   # al reactivar, vuelve limpio
            cambios.append("intentos_fallidos = 0"); cambios.append("bloqueado_hasta = NULL")
    if clave is not None:
        cambios.append("clave_hash = ?"); params.append(hash_clave(validar_clave(clave, actual["usuario"])))
        cambios.append("intentos_fallidos = 0"); cambios.append("bloqueado_hasta = NULL")
    if not cambios:
        return True
    with db.transaccion():
        db.escribir(f"UPDATE usuario_panel SET {', '.join(cambios)} WHERE id = ?", (*params, usuario_id))
        if activo is False or clave is not None:
            db.escribir("DELETE FROM sesion_panel WHERE usuario_id = ?", (usuario_id,))
    return True


def cambiar_mi_clave(usuario_id: int, actual: str, nueva: str) -> None:
    f = db.consultar_uno("SELECT usuario, clave_hash FROM usuario_panel WHERE id = ? AND activo = 1", (usuario_id,))
    if f is None or not verificar_clave(actual or "", f["clave_hash"]):
        raise ValueError("La contraseña actual no es correcta.")
    actualizar(usuario_id, clave=nueva)


# --------------------------------------------------------------------------- #
# Ingreso y sesiones
# --------------------------------------------------------------------------- #
def _sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ahora_dt() -> datetime:
    return datetime.fromisoformat(tiempo.ahora())


def ingresar(usuario: str, clave: str) -> tuple[str, dict, str]:
    """
    Devuelve (token, usuario, vence_en). Lanza PermissionError con el mismo mensaje
    si el usuario no existe, está desactivado, bloqueado o la clave no coincide.
    """
    u = (usuario or "").strip().lower()
    f = db.consultar_uno("SELECT * FROM usuario_panel WHERE usuario = ?", (u,)) if u else None
    ahora = tiempo.ahora()
    bloqueado = f is not None and f["bloqueado_hasta"] and f["bloqueado_hasta"] > ahora
    # Se calcula SIEMPRE un hash (con el de relleno si no hay usuario o está bloqueado).
    coincide = verificar_clave(clave or "", f["clave_hash"] if f is not None and not bloqueado else _HASH_RELLENO)
    if f is None or bloqueado or not f["activo"]:
        raise PermissionError(MENSAJE_INGRESO)
    if not coincide:
        intentos = f["intentos_fallidos"] + 1
        hasta = (_ahora_dt() + timedelta(minutes=BLOQUEO_MINUTOS)).isoformat(timespec="seconds") if intentos >= MAX_INTENTOS else None
        db.escribir("UPDATE usuario_panel SET intentos_fallidos = ?, bloqueado_hasta = ? WHERE id = ?",
                    (0 if hasta else intentos, hasta, f["id"]))
        raise PermissionError(MENSAJE_INGRESO)
    token = secrets.token_urlsafe(32)
    vence = (_ahora_dt() + timedelta(hours=VIDA_SESION_HORAS)).isoformat(timespec="seconds")
    with db.transaccion():
        db.escribir("DELETE FROM sesion_panel WHERE expira_en < ?", (ahora,))      # limpieza
        db.escribir("INSERT INTO sesion_panel (token_hash, usuario_id, creada_en, expira_en) VALUES (?,?,?,?)",
                    (_sha(token), f["id"], ahora, vence))
        db.escribir("UPDATE usuario_panel SET intentos_fallidos = 0, bloqueado_hasta = NULL, ultimo_ingreso = ? WHERE id = ?",
                    (ahora, f["id"]))
    return token, obtener(f["id"]), vence


def sesion(token: str) -> dict | None:
    """El usuario dueño de un token vigente (activo y sin vencer), o None."""
    if not token or len(token) > 200:
        return None
    f = db.consultar_uno(
        """SELECT u.id, u.usuario, u.nombre, u.permisos, u.activo, u.creado_en, u.ultimo_ingreso
           FROM sesion_panel s JOIN usuario_panel u ON u.id = s.usuario_id
           WHERE s.token_hash = ? AND s.expira_en > ? AND u.activo = 1""",
        (_sha(token), tiempo.ahora()))
    return None if f is None else _publico(f)


def cerrar_sesion(token: str) -> None:
    if token:
        db.escribir("DELETE FROM sesion_panel WHERE token_hash = ?", (_sha(token),))
