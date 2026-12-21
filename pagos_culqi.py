"""
pagos_culqi.py — cliente de Culqi (tarjeta y Yape con Culqi Checkout).

Contrato tomado de la documentación oficial (https://docs.culqi.com):
  1. El navegador abre Culqi Checkout con la LLAVE PÚBLICA (pk_...) y el monto
     que le da este servidor. Al pagar, Culqi le entrega un token (tkn_... de
     tarjeta, ype_... de Yape). El token por sí solo NO cobra nada.
  2. Este servidor crea el CARGO: POST {base}/charges con la LLAVE SECRETA
     (sk_..., Bearer), `amount` en céntimos, `currency_code`, `email` y
     `source_id` = el token. Con la tarjeta y con Yape basta el token.

Lo importante para el dinero (igual que con Niubiz): el cargo lo hace NUESTRO
servidor con el monto de la tabla `pago`; lo que mande el navegador (monto,
moneda) se ignora. `evaluar_cargo` exige que el cargo esté aprobado y que monto,
moneda y pedido coincidan con la venta antes de emitir ningún boleto.

POR VALIDAR en el ambiente de integración (con las llaves de prueba): la forma
exacta de la respuesta de un cargo exitoso. `cargo_aprobado` acepta las dos
formas que documenta Culqi (`outcome.type` o `response_code` = "venta_exitosa")
y exige además el id `chr_...` y `object` = "charge"; si Culqi respondiera otra
cosa, el cobro NO se da por bueno (falla cerrado) y queda para conciliar.

Credenciales solo por .env (CULQI_PUBLIC_KEY, CULQI_SECRET_KEY), nunca en el
código ni en los logs. De la tarjeta solo se guarda marca y 4 últimos dígitos.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal

import requests

log = logging.getLogger("tmt.culqi")

TIMEOUT = 30
MONEDA = "PEN"
BASE_POR_DEFECTO = "https://api.culqi.com/v2"
SCRIPT_CHECKOUT = "https://js.culqi.com/checkout-js"
NOMBRE_COMERCIO = "Transportes Moquegua Turismo"
EXITO = "venta_exitosa"
# Culqi limita la descripción del cargo a 80 caracteres.
MAX_DESCRIPCION = 80
# Los ids que Culqi acepta como origen del pago: tarjeta, Yape o tarjeta guardada.
_PATRON_TOKEN = re.compile(r"^(tkn|ype|crd)_(test|live)_[A-Za-z0-9]{6,64}$")
_PATRON_CARGO = re.compile(r"^chr_(test|live)_[A-Za-z0-9]{6,64}$")
# Campos del cargo que se guardan (sin número de tarjeta ni correo).
_CAMPOS_RESUMEN = ("id", "object", "amount", "currency_code", "capture", "reference_code",
                   "authorization_code", "creation_date")


class ErrorCulqi(RuntimeError):
    """Culqi no respondió o respondió algo inutilizable: NO se sabe si cobró. Sin secretos en el mensaje."""


class ErrorCulqiNoCobro(ErrorCulqi):
    """Culqi respondió que no procesó el cobro (llave inválida, límite, ruta): seguro que no se cobró."""


def token_valido(token: str) -> bool:
    """Forma de un token de Culqi (no prueba que exista: eso lo dice Culqi al cobrar)."""
    return bool(_PATRON_TOKEN.match(token or ""))


def a_centimos(monto: Decimal) -> int:
    """S/ 120.50 → 12050. El monto de Culqi va en céntimos, entero."""
    return int((monto.quantize(Decimal("0.01")) * 100).to_integral_value())


def _dict(valor) -> dict:
    return valor if isinstance(valor, dict) else {}


def cargo_aprobado(respuesta: dict) -> bool:
    """True si Culqi dice que el cargo se cobró, sin mirar el monto."""
    if not isinstance(respuesta, dict):
        return False
    if str(respuesta.get("object") or "") != "charge" or not _PATRON_CARGO.match(str(respuesta.get("id") or "")):
        return False
    if respuesta.get("capture") is False:
        return False            # autorizado pero sin capturar: todavía no es dinero cobrado
    veredicto = _dict(respuesta.get("outcome")).get("type") or respuesta.get("response_code")
    return str(veredicto or "") == EXITO


def evaluar_cargo(respuesta: dict, pedido: str, monto_esperado: Decimal) -> str | None:
    """
    ¿Este cargo prueba que se cobró lo que se tenía que cobrar? None si está
    bien; si no, el motivo. Función pura (como evaluar_autorizacion de Niubiz).
    """
    if not isinstance(respuesta, dict):
        return "respuesta de Culqi ilegible"
    if not cargo_aprobado(respuesta):
        resultado = _dict(respuesta.get("outcome"))
        codigo = respuesta.get("code") or respuesta.get("error_code") or resultado.get("code") or "?"
        tipo = respuesta.get("type") or resultado.get("type") or respuesta.get("response_code") or "desconocido"
        # `merchant_message` está pensado para el comercio; se recorta y se le quitan los números largos.
        detalle = str(respuesta.get("merchant_message") or resultado.get("merchant_message") or "")
        detalle = re.sub(r"\d{6,}", "…", detalle)[:120]
        return f"el cargo no está aprobado (tipo: {tipo}, código: {codigo}{', ' + detalle if detalle else ''})"
    if respuesta.get("amount") != a_centimos(monto_esperado):
        return f"monto cobrado {respuesta.get('amount')} céntimos distinto del esperado {a_centimos(monto_esperado)}"
    if str(respuesta.get("currency_code") or "").upper() != MONEDA:
        return f"moneda inesperada ({respuesta.get('currency_code')})"
    metadata = _dict(respuesta.get("metadata"))
    if str(metadata.get("pedido") or "") != str(pedido):
        return "el cargo es de otro pedido"
    return None


def resumen_cargo(respuesta: dict) -> dict:
    """Lo que se guarda en la base: id, estado y montos. Sin número de tarjeta ni correo."""
    if not isinstance(respuesta, dict):
        return {}
    resumen = {k: respuesta[k] for k in _CAMPOS_RESUMEN if k in respuesta}
    resultado = _dict(respuesta.get("outcome"))
    if resultado.get("type"):
        resumen["outcome.type"] = resultado["type"]
    if resultado.get("code"):
        resumen["outcome.code"] = resultado["code"]
    if respuesta.get("response_code"):
        resumen["response_code"] = respuesta["response_code"]
    for k in ("type", "code", "error_code"):
        if respuesta.get(k) is not None and not resumen.get(k):
            resumen[k] = respuesta[k]
    metadata = _dict(respuesta.get("metadata"))
    if metadata.get("pedido"):
        resumen["pedido"] = str(metadata["pedido"])
    fuente = _dict(respuesta.get("source"))
    marca = _dict(fuente.get("iin")).get("card_brand") or fuente.get("card_brand")
    if marca:
        resumen["BRAND"] = str(marca)
    # Solo los 4 últimos dígitos: es lo que JELAF registra para cruzar la venta con el cobro.
    numero = str(fuente.get("card_number") or fuente.get("last_four") or "")
    if re.search(r"\d{4}$", numero):
        resumen["ultimos4"] = numero[-4:]
    if fuente.get("type") == "yape" or str(fuente.get("id") or "").startswith("ype_"):
        resumen["billetera"] = "Yape"
    return resumen


def reconstruir(resumen: dict) -> dict:
    """Vuelve a armar, desde el resumen guardado, lo mínimo que `evaluar_cargo` necesita."""
    resumen = resumen if isinstance(resumen, dict) else {}
    respuesta = {k: resumen[k] for k in _CAMPOS_RESUMEN if k in resumen}
    respuesta["outcome"] = {k: resumen[f"outcome.{k}"] for k in ("type", "code") if f"outcome.{k}" in resumen}
    for k in ("response_code", "type", "code", "error_code"):
        if k in resumen:
            respuesta[k] = resumen[k]
    if resumen.get("pedido"):
        respuesta["metadata"] = {"pedido": resumen["pedido"]}
    return respuesta


def medio_tarjeta(resumen: dict) -> tuple[str | None, str | None]:
    """(medio, 4 últimos) para registrar el pago en JELAF; medio ∈ {"visa", "mastercard"} o None."""
    marca = str((resumen or {}).get("BRAND") or "").strip().lower()
    return (marca if marca in ("visa", "mastercard") else None), (resumen or {}).get("ultimos4")


def _motivo(r) -> str:
    """El porqué de un error de Culqi, corto y sin números largos (nunca datos de tarjeta)."""
    try:
        datos = r.json()
    except ValueError:
        return "sin detalle"
    if not isinstance(datos, dict):
        return "sin detalle"
    texto = str(datos.get("merchant_message") or datos.get("user_message") or datos.get("code") or "sin detalle")
    return re.sub(r"\d{6,}", "…", texto)[:120]


class ClienteCulqi:
    def __init__(self, base_url: str, public_key: str, secret_key: str):
        self.base_url = (base_url or BASE_POR_DEFECTO).rstrip("/")
        self.public_key = public_key
        self._secret_key = secret_key

    @property
    def configurado(self) -> bool:
        return bool(self.public_key and self._secret_key)

    def _cabeceras(self) -> dict:
        return {"Authorization": f"Bearer {self._secret_key}", "Content-Type": "application/json"}

    def crear_cargo(self, token: str, monto: Decimal, pedido: str, email: str, descripcion: str,
                    booking_id: str) -> dict:
        """
        Hace el CARGO. Devuelve la respuesta de Culqi tal cual (aprobada o
        rechazada: un rechazo de tarjeta también es una respuesta válida, con
        HTTP 4xx). Lanza ErrorCulqi solo si no hubo respuesta utilizable.
        Sin reintentos: reintentar un cobro a ciegas puede cobrar dos veces.
        """
        cuerpo = {
            "amount": a_centimos(monto),
            "currency_code": MONEDA,
            "email": email,
            "source_id": token,
            "description": descripcion[:MAX_DESCRIPCION],
            "metadata": {"pedido": pedido, "booking_id": booking_id},
        }
        try:
            r = requests.post(f"{self.base_url}/charges", headers=self._cabeceras(), json=cuerpo, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise ErrorCulqi(f"Culqi no respondió al cobrar ({type(e).__name__}).") from e
        try:
            datos = r.json()
        except ValueError as e:
            raise ErrorCulqi(f"Culqi respondió algo ilegible al cobrar ({r.status_code}).") from e
        if not isinstance(datos, dict):
            raise ErrorCulqi(f"Culqi respondió algo ilegible al cobrar ({r.status_code}).")
        if r.status_code in (401, 403, 404, 429):
            # Llave mala, sin permiso o límite de Culqi: no es un rechazo de tarjeta, pero tampoco hubo cobro.
            raise ErrorCulqiNoCobro(f"Culqi no aceptó la petición de cobro ({r.status_code}: {_motivo(r)}).")
        if r.status_code >= 500:
            raise ErrorCulqi(f"Culqi falló al cobrar ({r.status_code}: {_motivo(r)}).")
        return datos

    def consultar_cargo(self, cargo_id: str) -> dict:
        """GET /charges/{id}: solo lectura, para conciliar un cobro dudoso."""
        if not _PATRON_CARGO.match(cargo_id or ""):
            raise ErrorCulqi("Id de cargo inválido.")
        try:
            r = requests.get(f"{self.base_url}/charges/{cargo_id}", headers=self._cabeceras(), timeout=TIMEOUT)
            datos = r.json()
        except (requests.RequestException, ValueError) as e:
            raise ErrorCulqi(f"Culqi no respondió a la consulta ({type(e).__name__}).") from e
        if r.status_code != 200 or not isinstance(datos, dict):
            raise ErrorCulqi(f"Culqi respondió {r.status_code} a la consulta.")
        return datos
