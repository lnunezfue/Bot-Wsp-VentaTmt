"""
validar_correo.py — verificación del correo del cliente ANTES de mandarle los boletos.

Por qué (2026-11-16): el hosting del buzón remitente exige validar los correos antes de enviar,
porque cada rebote (dirección que no existe, error de tipeo) daña la reputación del remitente.

Las capas se aplican en orden y se detienen en la primera que rechaza. Las primeras son
gratis, locales y rápidas; la última es un servicio externo opcional (ZeroBounce).

  1. sintaxis      forma de la dirección (sin puntos dobles, sin espacios, un solo @...).
  2. reservado     dominios de ejemplo o prueba (example.com, *.test, *.invalid...).
  3. desechable    correos temporales (mailinator, yopmail...): nunca recibirán el boleto.
  4. error_tipeo   errores conocidos ("gmial.com", "hotmail.con"): se propone la dirección corregida.
  5. sin_servidor  el dominio no existe o no recibe correo (consulta DNS: MX, o A como respaldo).
  6. rechazado_servicio  ZeroBounce dice que el buzón no existe (solo con clave configurada).

Reglas de oro:
  - FALLO ABIERTO: si el DNS o el servicio externo no responden (o falta dnspython, o se acabó el
    saldo), el correo PASA. Una venta nunca se pierde por un problema de esta verificación.
  - El servidor es quien decide (/api/v2/venta/contacto). La ayuda del navegador
    (frontend/verificar-correo.js) solo avisa antes; nadie la puede saltar para colar un correo malo.
  - Ninguna capa envía un mensaje al cliente: solo se consultan servidores de nombres y, si se
    configura, la API de ZeroBounce (que recibe la dirección, no el nombre ni la venta).
"""

from __future__ import annotations

import difflib
import logging
import threading
import time
from dataclasses import dataclass

import correo as _correo

log = logging.getLogger("tmt.validar_correo")

# --------------------------------------------------------------------------- #
# Listas
# --------------------------------------------------------------------------- #
# Dominios que la gente escribe de verdad; sirven para sugerir una corrección.
DOMINIOS_COMUNES = (
    "gmail.com", "hotmail.com", "hotmail.es", "outlook.com", "outlook.es", "yahoo.com", "yahoo.es",
    "icloud.com", "live.com", "msn.com", "protonmail.com", "gmx.com",
)

# Errores de tipeo CONOCIDOS → dominio correcto. Con estos se rechaza (hay certeza de que el
# cliente quiso escribir otro); con una coincidencia solo aproximada (sugerir_dominio) se avisa.
ERRORES_CONOCIDOS = {
    "gmial.com": "gmail.com", "gmai.com": "gmail.com", "gmal.com": "gmail.com", "gmil.com": "gmail.com",
    "gnail.com": "gmail.com", "gamil.com": "gmail.com", "gmaill.com": "gmail.com", "gmails.com": "gmail.com",
    "gmail.con": "gmail.com", "gmail.co": "gmail.com", "gmail.cm": "gmail.com", "gmail.om": "gmail.com",
    "gmail.comm": "gmail.com", "gmail.vom": "gmail.com", "gmail.coom": "gmail.com", "gmail.cim": "gmail.com",
    "gmail.xom": "gmail.com", "gmeil.com": "gmail.com", "gmaol.com": "gmail.com", "ggmail.com": "gmail.com",
    "gmail.clm": "gmail.com", "gmail.ccom": "gmail.com", "gmail.ocm": "gmail.com",
    "hotmal.com": "hotmail.com", "hotmial.com": "hotmail.com", "hotmai.com": "hotmail.com",
    "hotmil.com": "hotmail.com", "hormail.com": "hotmail.com", "hotmaill.com": "hotmail.com",
    "hotmail.con": "hotmail.com", "hotmail.co": "hotmail.com", "hotmail.cm": "hotmail.com",
    "hotmail.om": "hotmail.com", "hotmail.comm": "hotmail.com", "hotmailcom": "hotmail.com",
    "outlok.com": "outlook.com", "outllook.com": "outlook.com", "outlook.con": "outlook.com",
    "outlook.co": "outlook.com", "outloo.com": "outlook.com", "outlook.cm": "outlook.com",
    "yaho.com": "yahoo.com", "yahooo.com": "yahoo.com", "yhoo.com": "yahoo.com", "yahoo.con": "yahoo.com",
    "yahoo.co": "yahoo.com", "yaoo.com": "yahoo.com", "yahoo.cm": "yahoo.com", "yahho.com": "yahoo.com",
    "iclod.com": "icloud.com", "icloud.con": "icloud.com", "iclould.com": "icloud.com", "icoud.com": "icloud.com",
}

# Correos temporales: reciben el mensaje unos minutos y desaparecen.
DOMINIOS_DESECHABLES = frozenset({
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "guerrillamail.org", "sharklasers.com",
    "10minutemail.com", "10minutemail.net", "tempmail.com", "temp-mail.org", "temp-mail.io", "tempmail.net",
    "yopmail.com", "yopmail.net", "yopmail.fr", "trashmail.com", "trashmail.net", "getnada.com",
    "dispostable.com", "maildrop.cc", "throwawaymail.com", "fakeinbox.com", "mohmal.com", "emailondeck.com",
    "tempail.com", "burnermail.io", "mailnesia.com", "spamgourmet.com", "moakt.com", "mintemail.com",
    "mytemp.email", "tmpmail.org", "tmpmail.net", "mail.tm", "discard.email", "33mail.com", "grr.la",
    "inboxkitten.com", "tempinbox.com", "mailcatch.com", "anonbox.net", "byom.de", "spam4.me",
})

# Nombres reservados por RFC 2606 / 6761: nunca reciben correo real. (Solo estos: otros "de relleno"
# como ejemplo.com sí los usa el equipo en sus pruebas.)
_RESERVADOS_EXACTOS = frozenset({"example.com", "example.org", "example.net"})
_RESERVADOS_TERMINACION = (".example", ".test", ".invalid", ".localhost", ".local", ".internal")

# --------------------------------------------------------------------------- #
# Resultado
# --------------------------------------------------------------------------- #
MENSAJES = {
    "sintaxis": "Revisa tu correo: parece estar mal escrito.",
    "reservado": "Ese correo no es real. Escribe tu correo personal para recibir tus boletos.",
    "desechable": "No aceptamos correos temporales. Escribe tu correo personal para recibir tus boletos.",
    "sin_servidor": "El dominio «{dominio}» no existe o no recibe correos. Revisa que esté bien escrito.",
    "rechazado_servicio": "Ese correo no existe o no puede recibir mensajes. Revisa que esté bien escrito.",
}


@dataclass(frozen=True)
class Veredicto:
    ok: bool
    motivo: str = ""              # sintaxis | reservado | desechable | error_tipeo | sin_servidor | rechazado_servicio
    mensaje: str = ""             # para mostrar al cliente
    sugerencia: str | None = None  # dirección completa corregida, si la hay (siempre válida en forma)
    capa: str = ""                # capa que decidió (para el registro y las pruebas)


OK = Veredicto(ok=True)


def partir(direccion: str) -> tuple[str, str]:
    """('usuario', 'dominio') en minúsculas; ('', '') si no hay un solo @."""
    texto = (direccion or "").strip().lower()
    if texto.count("@") != 1:
        return "", ""
    usuario, dominio = texto.split("@")
    return usuario, dominio


# --------------------------------------------------------------------------- #
# Capas locales (puras, sin red)
# --------------------------------------------------------------------------- #
def sintaxis_ok(direccion: str) -> bool:
    """La forma que ya exige correo.correo_valido, más las reglas que esa expresión no cubre."""
    texto = (direccion or "").strip().lower()
    if not _correo.correo_valido(texto):
        return False
    usuario, dominio = partir(texto)
    if not usuario or not dominio:
        return False
    if usuario.startswith(".") or usuario.endswith(".") or ".." in usuario:
        return False
    etiquetas = dominio.split(".")
    return all(e and not e.startswith("-") and not e.endswith("-") and len(e) <= 63 for e in etiquetas)


def es_reservado(dominio: str) -> bool:
    return dominio in _RESERVADOS_EXACTOS or dominio.endswith(_RESERVADOS_TERMINACION)


def es_desechable(dominio: str) -> bool:
    """El dominio, o cualquiera de sus padres, está en la lista (a@x.mailinator.com cuenta)."""
    partes = dominio.split(".")
    return any(".".join(partes[i:]) in DOMINIOS_DESECHABLES for i in range(len(partes) - 1))


def error_conocido(dominio: str) -> str | None:
    """Dominio correcto si `dominio` es un error de tipeo CONOCIDO; None si no."""
    return ERRORES_CONOCIDOS.get(dominio)


def sugerir_dominio(dominio: str) -> str | None:
    """
    Sugerencia para el aviso del formulario (nunca rechaza): primero los errores conocidos y
    después un parecido alto con un dominio común. Un dominio común exacto no se toca.
    """
    if dominio in DOMINIOS_COMUNES:
        return None
    conocido = error_conocido(dominio)
    if conocido:
        return conocido
    cercanos = difflib.get_close_matches(dominio, DOMINIOS_COMUNES, n=1, cutoff=0.86)
    return cercanos[0] if cercanos else None


# --------------------------------------------------------------------------- #
# Capa de red 1: ¿el dominio recibe correo? (DNS)
# --------------------------------------------------------------------------- #
_TTL_SI = 3600.0       # un dominio que existe: se recuerda 1 hora
_TTL_NO = 600.0        # un dominio inexistente: 10 min (por si lo acaban de crear)
_cache_dns: dict[str, tuple[float, bool]] = {}
_lock_cache = threading.Lock()


def _resolvedor(timeout: float):
    import dns.resolver
    r = dns.resolver.Resolver()
    r.lifetime = timeout
    r.timeout = timeout
    return r


def tiene_servidor_correo(dominio: str, *, resolvedor=None, timeout: float = 3.0, reloj=time.monotonic):
    """
    True: el dominio puede recibir correo. False: seguro que no (no existe, o publica "MX nulo").
    None: no se pudo saber (DNS caído, tiempo agotado, falta dnspython): el llamador DEBE aceptar.
    """
    ahora = reloj()
    with _lock_cache:
        guardado = _cache_dns.get(dominio)
        if guardado and guardado[0] > ahora:
            return guardado[1]
    try:
        import dns.exception
        import dns.resolver
    except ImportError:
        log.warning("dnspython no está instalado: no se comprueba si el dominio recibe correo.")
        return None
    r = resolvedor or _resolvedor(timeout)
    try:
        try:
            respuesta = r.resolve(dominio, "MX")
            salidas = [str(x.exchange).rstrip(".") for x in respuesta]
            existe = any(salidas)          # un único MX "." (nulo, RFC 7505) significa "no recibo correo"
        except dns.resolver.NoAnswer:
            # Sin MX: la regla de SMTP es probar el propio dominio (registro A / AAAA).
            existe = False
            for tipo in ("A", "AAAA"):
                try:
                    r.resolve(dominio, tipo)
                    existe = True
                    break
                except dns.resolver.NoAnswer:
                    continue
    except dns.resolver.NXDOMAIN:
        existe = False
    except (dns.exception.DNSException, OSError) as e:
        log.info("DNS sin respuesta para %s (%s): se acepta.", dominio, type(e).__name__)
        return None
    with _lock_cache:
        _cache_dns[dominio] = (ahora + (_TTL_SI if existe else _TTL_NO), existe)
    return existe


# --------------------------------------------------------------------------- #
# Capa de red 2 (opcional): ZeroBounce
# --------------------------------------------------------------------------- #
URL_ZEROBOUNCE = "https://api.zerobounce.net/v2/validate"
# POR VALIDAR con la cuenta real de TMT: el nombre de los campos sale de la documentación pública
# de ZeroBounce (status = valid | invalid | catch-all | unknown | spamtrap | abuse | do_not_mail).
_ESTADOS_RECHAZADOS = frozenset({"invalid", "spamtrap", "abuse", "do_not_mail"})
_cache_servicio: dict[str, tuple[float, bool]] = {}
_TTL_SERVICIO = 7 * 24 * 3600.0   # un correo ya consultado no se paga otra vez en 7 días


def consultar_zerobounce(direccion: str, clave: str, *, http=None, timeout: float = 5.0, reloj=time.monotonic):
    """
    True: el servicio dice que el buzón existe. False: dice que no. None: no hay respuesta útil
    (sin red, clave mala, saldo agotado, estado "unknown"...): el llamador DEBE aceptar.
    """
    ahora = reloj()
    with _lock_cache:
        guardado = _cache_servicio.get(direccion)
        if guardado and guardado[0] > ahora:
            return guardado[1]
    if http is None:
        import requests as http
    try:
        r = http.get(URL_ZEROBOUNCE, params={"api_key": clave, "email": direccion}, timeout=timeout)
        datos = r.json()
    except Exception as e:  # noqa: BLE001 — cualquier fallo del servicio externo = no se sabe
        log.warning("ZeroBounce no respondió (%s): se acepta el correo.", type(e).__name__)
        return None
    if not isinstance(datos, dict) or datos.get("error") or "status" not in datos:
        # Con {"error": ...} ZeroBounce avisa clave inválida o créditos agotados. No se registra la clave.
        log.warning("ZeroBounce no pudo validar (clave o créditos): se acepta el correo.")
        return None
    estado = str(datos.get("status") or "").lower()
    if estado == "unknown":
        return None
    existe = estado not in _ESTADOS_RECHAZADOS
    with _lock_cache:
        _cache_servicio[direccion] = (ahora + _TTL_SERVICIO, existe)
    return existe


# --------------------------------------------------------------------------- #
# La verificación completa
# --------------------------------------------------------------------------- #
def verificar(direccion: str, *, dns: bool = True, resolvedor=None, clave_servicio: str = "",
              http=None) -> Veredicto:
    """
    Aplica las capas en orden. `dns=False` omite las consultas de red (desarrollo y pruebas);
    `clave_servicio` vacía omite ZeroBounce. Nunca lanza: ante cualquier imprevisto, acepta.
    """
    texto = (direccion or "").strip().lower()
    if not sintaxis_ok(texto):
        return Veredicto(False, "sintaxis", MENSAJES["sintaxis"], None, "sintaxis")
    usuario, dominio = partir(texto)

    if es_reservado(dominio):
        return Veredicto(False, "reservado", MENSAJES["reservado"], None, "reservado")
    if es_desechable(dominio):
        return Veredicto(False, "desechable", MENSAJES["desechable"], None, "desechable")

    corregido = error_conocido(dominio)
    if corregido:
        sugerida = f"{usuario}@{corregido}"
        return Veredicto(False, "error_tipeo", f"¿Quisiste decir {sugerida}?", sugerida, "error_tipeo")

    try:
        if dns and tiene_servidor_correo(dominio, resolvedor=resolvedor) is False:
            return Veredicto(False, "sin_servidor", MENSAJES["sin_servidor"].format(dominio=dominio), None,
                             "sin_servidor")
        if clave_servicio and consultar_zerobounce(texto, clave_servicio, http=http) is False:
            return Veredicto(False, "rechazado_servicio", MENSAJES["rechazado_servicio"], None,
                             "rechazado_servicio")
    except Exception:  # noqa: BLE001 — esta verificación nunca puede tumbar una venta
        log.exception("Falló la verificación de correo; se acepta.")
    return OK


def limpiar_caches() -> None:
    """Solo para las pruebas."""
    with _lock_cache:
        _cache_dns.clear()
        _cache_servicio.clear()
