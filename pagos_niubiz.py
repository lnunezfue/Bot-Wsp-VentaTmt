"""
pagos_niubiz.py — cliente de Niubiz (pago con tarjeta, formulario de checkout.js).

Contrato tomado de la integración del compañero, probada contra el sandbox
de Niubiz (apisandbox.vnforappstest.com):
  1. GET  /api.security/v1/security                        (Basic usuario:clave) → token
  2. POST /api.ecommerce/v2/ecommerce/token/session/<comercio>                   → sessionKey
     El navegador abre checkout.js con ese sessionKey; al pagar, Niubiz envía
     por POST (formulario) un `transactionToken` a nuestra URL de `action`.
  3. POST /api.authorization/v3/authorization/ecommerce/<comercio>               → autorización

Lo importante para el dinero: con TARJETA el cargo ocurre recién en el paso 3,
y ese paso lo hace NUESTRO servidor con el monto que calculó el servidor. Un
transactionToken que nunca se autoriza no cobra nada. Con YAPE dentro del
formulario no: el cobro ocurre sin nuestra autorización (incidencia de la
compra 258e7a3a…, 17/10, confirmado con la consulta de Yape el 22/10). Por eso
existe `transacciones_yape` (solo lectura). Además:
  - el monto y el número de pedido salen de la tabla `pago`, nunca del navegador;
  - `evaluar_autorizacion` exige STATUS=Authorized y ACTION_CODE=000, y que
    monto, moneda y pedido (si Niubiz los devuelve) coincidan.
  - En JELAF la venta se registra como tarjeta VISA/MASTERCARD con los 4
    últimos dígitos (`medio_tarjeta`); de la tarjeta no se guarda nada más.

Diferencias con el código original, a propósito: credenciales solo por .env
(el original las tenía escritas y el repo es público, S6), sin `print` de la
respuesta (trae datos de la tarjeta) y solo se guarda un resumen sin PAN ni
titular (`resumen_autorizacion`).
"""

from __future__ import annotations

import base64
import logging
import re
from decimal import Decimal

import requests

from jelaf_http import a_decimal

log = logging.getLogger("tmt.niubiz")

TIMEOUT = 30
MONEDA = "PEN"
# Observación de Niubiz (2026-11-09): el formulario debe mostrar el logo del comercio
# (data-merchantlogo, 187x40 px sugerido) y, si no hubiera logo, el nombre (data-merchantname).
NOMBRE_COMERCIO = "Transportes Moquegua Turismo"
ARCHIVO_LOGO = "logo-niubiz.png"      # vive en frontend/, junto a pago.html
# ISO 4217 numérico: Niubiz a veces devuelve la moneda así en dataMap.
_MONEDAS_PEN = frozenset({"PEN", "604", "0604"})
# El token de seguridad de Niubiz es de UN solo uso: la segunda sesión con el
# mismo token responde 400 "Token has been used before" (sonda en el sandbox,
# 2026-10-10). Antes se guardaba 50 minutos y, tras el primer pago con tarjeta,
# nadie más podía abrir el formulario hasta reiniciar el backend. Ahora se pide
# uno nuevo para cada sesión y cada autorización.
# Datos que exige el antifraude de Niubiz y que el bot no recolecta: los mismos
# valores fijos con los que se probó en sandbox. No son datos del cliente.
_ANTIFRAUDE_FIJO = {
    "cardholderCity": "Tacna",
    "cardholderCountry": "PE",
    "cardholderAddress": "Transportes Moquegua Turismo",
    "cardholderPostalCode": "23001",
    "cardholderState": "TAC",
    "cardholderPhoneNumber": "999999999",
}
_UBICACION_SERVICIO = {
    "serviceLocationCityName": "Tacna",
    "serviceLocationCountrySubdivisionCode": "TAC",
    "serviceLocationCountryCode": "PER",
    "serviceLocationPostalCode": "23001",
}
# Campos que se guardan de la autorización (para conciliar y reembolsar).
# Nada de número de tarjeta, titular ni correo.
_CAMPOS_RESUMEN = ("STATUS", "ACTION_CODE", "ACTION_DESCRIPTION", "TRACE_NUMBER", "TRANSACTION_ID",
                   "AUTHORIZATION_CODE", "ID_UNICO", "BRAND", "TRANSACTION_DATE")


class ErrorNiubiz(RuntimeError):
    """Niubiz no respondió o respondió algo inutilizable. El mensaje no contiene secretos."""


def _motivo(r) -> str:
    """El porqué de un rechazo de Niubiz (errorMessage/errorCode), corto. Nunca datos de tarjeta:
    en una sesión no hay tarjeta todavía."""
    try:
        datos = r.json()
    except ValueError:
        return "sin detalle"
    if not isinstance(datos, dict):
        return "sin detalle"
    texto = str(datos.get("errorMessage") or datos.get("message") or datos.get("errorCode") or "sin detalle")
    return re.sub(r"\d{6,}", "…", texto)[:120]


def _datamap(respuesta: dict) -> dict:
    datos = respuesta.get("dataMap")
    return datos if isinstance(datos, dict) else {}


def _orden(respuesta: dict) -> dict:
    datos = respuesta.get("order")
    return datos if isinstance(datos, dict) else {}


def autorizada(respuesta: dict) -> bool:
    """True si Niubiz dice que el cargo se aprobó, sin mirar el monto."""
    dm = _datamap(respuesta)
    return str(dm.get("STATUS") or "").lower() == "authorized" and str(dm.get("ACTION_CODE") or "") == "000"


def evaluar_autorizacion(respuesta: dict, pedido: str, monto_esperado: Decimal) -> str | None:
    """
    ¿Esta autorización prueba que se cobró lo que se tenía que cobrar?
    None si está bien; si no, el motivo. Función pura (como evaluar_orden de Yupy).
    """
    if not isinstance(respuesta, dict):
        return "respuesta de Niubiz ilegible"
    dm, orden = _datamap(respuesta), _orden(respuesta)
    if not autorizada(respuesta):
        # Un rechazo de tarjeta viene en `data` (no en `dataMap`) y un error de
        # Niubiz (p. ej. token ya usado) en errorMessage/errorCode: se muestra el
        # motivo real en vez de "desconocido".
        detalle = dm or (respuesta.get("data") if isinstance(respuesta.get("data"), dict) else {})
        estado = detalle.get("STATUS") or respuesta.get("errorMessage") or "desconocido"
        codigo = detalle.get("ACTION_CODE") or respuesta.get("errorCode") or "?"
        descripcion = detalle.get("ACTION_DESCRIPTION")
        return (f"el pago no está autorizado (estado: {estado}, código: {codigo}"
                f"{', ' + str(descripcion) if descripcion else ''})")
    esperado = monto_esperado.quantize(Decimal("0.01"))
    for monto in (orden.get("amount"), orden.get("authorizedAmount"), dm.get("AMOUNT")):
        if monto not in (None, "") and a_decimal(monto) != esperado:
            return f"monto autorizado S/ {a_decimal(monto)} distinto del esperado S/ {esperado}"
    for moneda in (orden.get("currency"), dm.get("CURRENCY")):
        if moneda not in (None, "") and str(moneda).upper() not in _MONEDAS_PEN:
            return f"moneda inesperada ({moneda})"
    numero = orden.get("purchaseNumber")
    if numero not in (None, "") and str(numero) != str(pedido):
        return "la autorización es de otro pedido"
    return None


def resumen_autorizacion(respuesta: dict) -> dict:
    """Lo que se guarda en la base: estado, códigos y montos. Sin datos de la tarjeta."""
    dm, orden = _datamap(respuesta), _orden(respuesta)
    resumen = {k: dm[k] for k in _CAMPOS_RESUMEN if k in dm}
    for k in ("purchaseNumber", "amount", "authorizedAmount", "currency", "transactionId", "actionCode"):
        if k in orden:
            resumen[f"order.{k}"] = orden[k]
    if "dataMap" not in respuesta and "data" in respuesta:   # rechazo: Niubiz responde en `data`
        datos = respuesta.get("data") if isinstance(respuesta.get("data"), dict) else {}
        resumen.update({k: datos[k] for k in _CAMPOS_RESUMEN if k in datos})
    if respuesta.get("errorCode") is not None:
        resumen["errorCode"] = respuesta.get("errorCode")
    # Solo los 4 últimos dígitos (nunca el número enmascarado completo): es lo
    # que JELAF registra para cruzar la venta con el cobro (decisión de la
    # empresa, docs/descubrimiento-venta-http.md "Registro del pago en JELAF").
    tarjeta = str(dm.get("CARD") or "")
    if re.search(r"\d{4}$", tarjeta):
        resumen["ultimos4"] = tarjeta[-4:]
    return resumen


def medio_tarjeta(resumen: dict) -> tuple[str | None, str | None]:
    """
    (medio, 4 últimos dígitos) de una autorización guardada, para registrar el
    pago en JELAF: medio ∈ {"visa", "mastercard"} o None si la marca no está en
    el catálogo de JELAF (entonces se usa JELAF_TARJETA_DEFECTO).
    """
    marca = str((resumen or {}).get("BRAND") or "").strip().lower()
    medio = marca if marca in ("visa", "mastercard") else None
    return medio, (resumen or {}).get("ultimos4")


# --------------------------------------------------------------------------- #
# Yape dentro del formulario: consulta de QR Manager (SOLO LECTURA)
# --------------------------------------------------------------------------- #
# Contrato visto en producción el 22/10/2026 con prueba_consulta_niubiz.py
# (docs/PLAN_SEGUIMIENTO_PAGO.md, B1): POST transactionQuery/{comercio} con
# {"fechaInicio","fechaFin"} → {"codeResponse": 0, "transactions": [...]}. Lista
# solo Yape (programName "YAPE"), pagados (TP, con operationNumber) e intentos no
# pagados (TD). Las tarjetas NO salen aquí: su prueba es nuestra autorización.
# cardNumber nunca se guarda ni se muestra: en Yape puede ser el celular.
CAMPOS_YAPE = ("fechaHoraTransaction", "amount", "currency", "status", "purchaseNumber", "operationNumber",
               "transactionId", "programName", "transactionType", "flow", "fechaHoraVoid")
# Por validar con Niubiz: lectura de los datos del 22/10 (TD se repite al reintentar).
ESTADOS_YAPE = {"TP": "Pagado", "TD": "No pagado"}
# Consulta del 11/11/2026 (docs/PLAN_SEGUIMIENTO_PAGO.md, cuarta prueba): la misma lista trae también
# Plin, con el nombre de la billetera en programName ("LUKITA", "INTERBANK"), no solo "YAPE". El
# veredicto vale igual para todas; aquí solo se elige cómo nombrarla en el panel.
_NOMBRES_BILLETERA = {"YAPE": "Yape"}


def billetera(t: dict) -> str:
    """Nombre de la billetera con que se pagó, tal como lo da Niubiz ("Yape", "Interbank", "Lukita")."""
    nombre = re.sub(r"[^\w .-]", "", str((t or {}).get("programName") or "")).strip().upper()[:30]
    return _NOMBRES_BILLETERA.get(nombre, nombre.title()) if nombre else "billetera"


def limpiar_transaccion(t: dict) -> dict:
    """Solo los campos útiles; purchaseNumber llega como número y se guarda como texto."""
    limpio = {k: t.get(k) for k in CAMPOS_YAPE if t.get(k) is not None}
    if "purchaseNumber" in limpio:
        limpio["purchaseNumber"] = str(limpio["purchaseNumber"])
    return limpio


def yape_de_pedidos(transacciones: list[dict], pedidos) -> list[dict]:
    """Los intentos de Yape de estos pedidos, del más antiguo al más nuevo."""
    buscados = {str(p) for p in pedidos if p}
    propios = [t for t in transacciones if str(t.get("purchaseNumber")) in buscados]
    return sorted(propios, key=lambda t: str(t.get("fechaHoraTransaction") or ""))


def _hora(fecha: str | None) -> str:
    """'2026-10-21 17:27:56.0' → '21/10 17:27:56'."""
    f = str(fecha or "")
    if len(f) < 19:
        return f
    return f"{f[8:10]}/{f[5:7]} {f[11:19]}"


def veredicto_niubiz(intentos: list[dict] | None, autorizacion: dict | None, monto: Decimal) -> dict:
    """
    ¿Qué dice Niubiz de esta compra? Función pura para el panel; SUGIERE, nunca emite.
    intentos: los Yape de sus pedidos (None = la consulta falló). autorizacion: el
    resumen guardado de la tarjeta (pago.autorizacion) o None.
    """
    esperado = monto.quantize(Decimal("0.01"))
    pagados = [t for t in intentos or [] if t.get("status") == "TP" and not t.get("fechaHoraVoid")]
    exacto = next((t for t in pagados if a_decimal(t.get("amount")) == esperado), None)
    if exacto:
        return {"estado": "yape_pagado", "tono": "ok", "billetera": billetera(exacto), "titulo": f"Pagado con {billetera(exacto)}",
                "detalle": f"S/ {esperado} · op. {exacto.get('operationNumber') or '—'} · {_hora(exacto.get('fechaHoraTransaction'))}",
                "accion": "El cliente pagó. Si no tiene boleto: emítelo a mano en JELAF o gestiona la devolución "
                          "de esa operación, y avísale.",
                "operacion": exacto.get("operationNumber")}
    if pagados:
        t = pagados[-1]
        return {"estado": "yape_otro_monto", "tono": "warn", "titulo": f"Pagado con {billetera(t)}, pero otro monto",
                "detalle": f"S/ {a_decimal(t.get('amount'))} (se esperaba S/ {esperado}) · op. {t.get('operationNumber') or '—'}",
                "accion": "No emitas: revisa el cobro con Tesorería en el portal de Niubiz.",
                "operacion": t.get("operationNumber")}
    if autorizacion:
        respuesta = reconstruir(autorizacion)
        if autorizada(respuesta):
            # El pedido es el de la propia autorización: aquí solo importan monto y moneda.
            problema = evaluar_autorizacion(respuesta, str(autorizacion.get("order.purchaseNumber") or ""), monto)
            marca = autorizacion.get("BRAND") or "tarjeta"
            ult = autorizacion.get("ultimos4")
            return {"estado": "tarjeta_pagada" if problema is None else "tarjeta_otro_monto",
                    "tono": "ok" if problema is None else "warn",
                    "titulo": "Pagado con tarjeta" if problema is None else "Tarjeta cobrada, pero con un problema",
                    "detalle": f"{str(marca).upper()}{' ••' + ult if ult else ''} · cód. {autorizacion.get('AUTHORIZATION_CODE') or '—'}"
                               + (f" · {problema}" if problema else ""),
                    "accion": "El cliente pagó con tarjeta. Si no tiene boleto: emítelo a mano en JELAF o gestiona la devolución."
                              if problema is None else "No emitas: revisa el cobro con Tesorería en el portal de Niubiz."}
        return {"estado": "tarjeta_rechazada", "tono": "no", "titulo": "Tarjeta rechazada",
                "detalle": str(autorizacion.get("ACTION_DESCRIPTION") or autorizacion.get("STATUS") or "sin detalle"),
                "accion": "No hubo cobro. Si el cliente quiere, puede intentar con otra tarjeta o con Yape o Plin."}
    anulado = next((t for t in intentos or [] if t.get("status") == "TP" and t.get("fechaHoraVoid")), None)
    if anulado:
        return {"estado": "yape_anulado", "tono": "no", "titulo": f"Pagó con {billetera(anulado)} y el pago se anuló",
                "detalle": f"op. {anulado.get('operationNumber') or '—'} · anulado {_hora(anulado.get('fechaHoraVoid'))}",
                "accion": "El cobro se anuló en Niubiz: confirma en el portal que se le devolvió al cliente.",
                "operacion": anulado.get("operationNumber")}
    if intentos is None:
        return {"estado": "sin_respuesta", "tono": "warn", "titulo": "No se pudo consultar Niubiz",
                "detalle": "sin respuesta", "accion": "No se sabe si pagó: vuelve a consultar en un momento o busca "
                                                      "el pedido en el portal de Niubiz."}
    if intentos:
        return {"estado": "yape_no_pagado", "tono": "no", "titulo": f"Intentó con {billetera(intentos[-1])} y no pagó",
                "detalle": f"{len(intentos)} {'intento' if len(intentos) == 1 else 'intentos'}, ninguno pagado",
                "accion": "Niubiz no cobró nada. Si el cliente dice que pagó, pídele la captura del pago y "
                          "búscala en el portal antes de cerrar."}
    return {"estado": "sin_pago", "tono": "no", "titulo": "Niubiz no tiene ningún pago",
            "detalle": "ni con Yape o Plin ni con tarjeta",
            "accion": "El cliente no llegó a pagar: no hubo cobro. Se puede cerrar con «No requiere acción»."}


def reconstruir(resumen: dict) -> dict:
    """Vuelve a armar, desde el resumen guardado, la forma que espera evaluar_autorizacion."""
    orden = {k.split(".", 1)[1]: v for k, v in resumen.items() if k.startswith("order.")}
    return {"dataMap": {k: v for k, v in resumen.items() if "." not in k}, "order": orden}


def fecha_hora(texto) -> str | None:
    """
    TRANSACTION_DATE de Niubiz (aammddHHMMSS, 12 dígitos) → "dd/mm/aaaa HH:MM:SS".
    None si no tiene esa forma: la pantalla usa entonces la hora del servidor.
    """
    t = str(texto or "").strip()
    if not re.fullmatch(r"\d{12}", t):
        return None
    aa, mm, dd, hh, mi, ss = (t[i:i + 2] for i in range(0, 12, 2))
    if not (1 <= int(mm) <= 12 and 1 <= int(dd) <= 31 and int(hh) < 24 and int(mi) < 60 and int(ss) < 60):
        return None
    return f"{dd}/{mm}/20{aa} {hh}:{mi}:{ss}"


def resultado_para_pantalla(resumen: dict, pedido: str, monto: Decimal) -> dict:
    """
    Los datos que Niubiz exige mostrar al cliente al volver del pago (certificación,
    2026-11-09): número de pedido, fecha y hora, importe, moneda y, si no se aprobó,
    la descripción de la denegación (ACTION_DESCRIPTION). Sale solo de la autorización
    guardada (sin datos de la tarjeta). `estado`:
      aprobado    cobró lo que correspondía;
      denegado    Niubiz no autorizó el cargo;
      en_revision Niubiz cobró, pero no lo esperado: no se emite y el equipo lo revisa,
                  así que la pantalla NO debe invitar a pagar otra vez.
    """
    respuesta = reconstruir(resumen)
    if evaluar_autorizacion(respuesta, pedido, monto) is None:
        estado = "aprobado"
    elif autorizada(respuesta):
        estado = "en_revision"
    else:
        estado = "denegado"
    descripcion = re.sub(r"[\x00-\x1f\x7f]", " ", str(_datamap(respuesta).get("ACTION_DESCRIPTION") or "")).strip()
    return {
        "estado": estado,
        "pedido": str(pedido),
        "fecha_hora": fecha_hora(_datamap(respuesta).get("TRANSACTION_DATE")),
        "importe": f"{monto.quantize(Decimal('0.01'))}",
        "moneda": MONEDA,
        "descripcion": descripcion[:200] or None,
    }


class ClienteNiubiz:
    def __init__(self, base_url: str, merchant_id: str, usuario: str, password: str):
        self.base_url = base_url.rstrip("/")
        self.merchant_id = merchant_id
        self._usuario = usuario
        self._password = password

    @property
    def configurado(self) -> bool:
        return bool(self.base_url and self.merchant_id and self._usuario and self._password)

    def _token_seguridad(self) -> str:
        """Token NUEVO en cada llamada: Niubiz no acepta uno ya usado (ver arriba)."""
        credencial = base64.b64encode(f"{self._usuario}:{self._password}".encode()).decode()
        try:
            r = requests.get(
                f"{self.base_url}/api.security/v1/security",
                headers={"Authorization": f"Basic {credencial}", "Accept": "*/*"},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            raise ErrorNiubiz(f"Niubiz no respondió al autenticar ({type(e).__name__}).") from e
        if r.status_code not in (200, 201):
            raise ErrorNiubiz(f"Niubiz rechazó la autenticación ({r.status_code}).")
        token = r.text.strip().strip('"')
        if not token:
            raise ErrorNiubiz("Niubiz no devolvió el token de seguridad.")
        return token

    def crear_sesion(self, monto: Decimal, ip_cliente: str, id_cliente: str) -> str:
        """sessionKey para abrir el formulario de checkout.js por `monto` (lo pone el servidor)."""
        token = self._token_seguridad()
        try:
            r = requests.post(
                f"{self.base_url}/api.ecommerce/v2/ecommerce/token/session/{self.merchant_id}",
                headers={"Authorization": token, "Content-Type": "application/json"},
                json={
                    "channel": "web",
                    "amount": float(monto.quantize(Decimal("0.01"))),
                    # MDD*: valores con los que se probó en sandbox (el bot no pide correo).
                    "antifraud": {
                        "clientIp": ip_cliente or "127.0.0.1",
                        "merchantDefineData": {"MDD4": "cliente@email.com", "MDD32": id_cliente[:40],
                                               "MDD75": "Invitado", "MDD77": 1},
                    },
                    "dataMap": _ANTIFRAUDE_FIJO,
                },
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            raise ErrorNiubiz(f"Niubiz no respondió al crear la sesión ({type(e).__name__}).") from e
        if r.status_code not in (200, 201):
            raise ErrorNiubiz(f"Niubiz rechazó la sesión ({r.status_code}: {_motivo(r)}).")
        clave = (r.json() or {}).get("sessionKey")
        if not clave:
            raise ErrorNiubiz("Niubiz no devolvió sessionKey.")
        return clave

    def transacciones_yape(self, dia: str) -> list[dict]:
        """
        SOLO LECTURA: los Yape (pagados o intentados) de un día, ya sin datos del
        pagador (`limpiar_transaccion`). Token nuevo por consulta (N32-SN). Lanza
        ErrorNiubiz si no hay una respuesta clara: eso nunca se lee como «no pagó».
        """
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dia or ""):
            raise ValueError("Día en formato AAAA-MM-DD.")
        token = self._token_seguridad()
        try:
            r = requests.post(
                f"{self.base_url}/api.qr.manager/v1/qr/transactionQuery/{self.merchant_id}",
                headers={"Authorization": token, "Content-Type": "application/json"},
                json={"fechaInicio": dia, "fechaFin": dia},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            raise ErrorNiubiz(f"Niubiz no respondió a la consulta de Yape ({type(e).__name__}).") from e
        if r.status_code != 200:
            raise ErrorNiubiz(f"Niubiz rechazó la consulta de Yape ({r.status_code}: {_motivo(r)}).")
        try:
            datos = r.json()
        except ValueError as e:
            raise ErrorNiubiz("Niubiz respondió algo ilegible a la consulta de Yape.") from e
        if not isinstance(datos, dict):
            raise ErrorNiubiz("Niubiz respondió algo ilegible a la consulta de Yape.")
        lista = datos.get("transactions")
        lista = [lista] if isinstance(lista, dict) else lista if isinstance(lista, list) else []
        if str(datos.get("codeResponse")) != "0" and not lista:
            raise ErrorNiubiz(f"Niubiz no devolvió la lista de Yape (código {datos.get('codeResponse')}).")
        return [limpiar_transaccion(t) for t in lista if isinstance(t, dict)]

    def autorizar(self, transaction_token: str, pedido: str, monto: Decimal, url_comercio: str) -> dict:
        """
        Hace el CARGO. Devuelve la respuesta de Niubiz tal cual (aprobada o
        rechazada: un rechazo también es una respuesta válida). Lanza
        ErrorNiubiz solo si no hubo respuesta utilizable.
        """
        token = self._token_seguridad()
        try:
            r = requests.post(
                f"{self.base_url}/api.authorization/v3/authorization/ecommerce/{self.merchant_id}",
                headers={"Authorization": token, "Content-Type": "application/json"},
                json={
                    "channel": "web",
                    "captureType": "manual",
                    "countable": True,
                    "order": {
                        "tokenId": transaction_token,
                        "purchaseNumber": pedido,
                        "amount": float(monto.quantize(Decimal("0.01"))),
                        "currency": MONEDA,
                    },
                    "dataMap": {"urlAddress": url_comercio, **_UBICACION_SERVICIO},
                },
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            raise ErrorNiubiz(f"Niubiz no respondió al autorizar ({type(e).__name__}).") from e
        try:
            datos = r.json()
        except ValueError as e:
            raise ErrorNiubiz(f"Niubiz respondió algo ilegible al autorizar ({r.status_code}).") from e
        if not isinstance(datos, dict):
            raise ErrorNiubiz(f"Niubiz respondió algo ilegible al autorizar ({r.status_code}).")
        return datos
