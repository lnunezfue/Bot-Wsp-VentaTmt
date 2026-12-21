"""
masivo/motor.py — Emisión masiva de pasajes en JELAF desde un Excel, SIN navegador.

Lógica de `masivo_http.py` (la ventana de escritorio del equipo) sin cambios en
la venta: misma secuencia de llamadas que boletería y que el bot,

  login → lista-itinerarios → turnos (plano) → bloquearAsiento →
  consultar-usuario + promociones → grabar-pasajero →
  liberarArregloAsientos → grabar-venta → convertir-venta-to-base64 → grabar-log

y las mismas reglas: SIMULACIÓN por defecto, nunca reintenta grabar-venta (si
JELAF no responde claro se mira el plano y se DETIENE el lote), suelta el
asiento si algo falla antes de emitir, no vende dos veces al mismo DNI en el
mismo bus, y un precio se rechaza si la pantalla de JELAF no lo dejaría
pasar (problema_de_precio; la clave de descuento no está capturada).

Cambios para correr en el servidor (masivo/api.py, página /beta/masivo/):
  - Sin la ventana ni la librería de tablas: las filas llegan ya leídas del
    Excel (la página lo lee en el navegador) como diccionarios de texto, y la
    página arma el Excel de resultados.
  - `emision`: la venta se hace dentro del MISMO candado de emisión que las
    ventas de WhatsApp (regla 3: emisión de a una; no está confirmado que cada
    usuario de JELAF tenga su propia caja).

Columnas del Excel: ORIGEN, DESTINO, FECHA, HORA, DNI, NOMBRES, PATERNO,
MATERNO, SEXO, PRECIO, OPERACION. Opcionales: RUC, RAZON_SOCIAL, DIRECCION (con
RUC la fila se emite como FACTURA al RUC; sin RUC, boleta).
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import requests

# La factura se arma con los mismos tipos que el bot (no se copian): así el RUC
# se valida igual y los campos de factura salen idénticos.
from venta_jelaf import Facturacion, ruc_valido

# --------------------------------------------------------------------------- #
# Constantes de JELAF (capturas reales, ver docs del bot)
# --------------------------------------------------------------------------- #
URL_BASE = "https://moquegua.2jelaf.net.pe/pasajes"
TIMEOUT_HTTP = 15
# La web de JELAF manda literalmente "Token undefined" en todas sus peticiones
# (su JS concatena una variable que nunca define). Se replica tal cual.
AUTORIZACION_JELAF = "Token undefined"
PAUSA_MINIMA_ENTRE_LOGINS = 30   # JELAF empieza a fallar con logins muy seguidos

# Código de cada ciudad (CodiOrigen/CodiDestino), leído de la pantalla de venta.
CIUDADES_CODIGOS = {
    "LIMA": 1, "TACNA": 2, "AREQUIPA": 3, "MOLLENDO": 4, "ILO": 5, "MOQUEGUA": 6, "ICA": 7, "NASCA": 8,
    "CAMANA": 9, "KM48": 10, "ALTO SIGUAS": 11, "ATICO": 12, "CHALA": 13, "YAUCA": 14, "CAMIARA": 15,
    "FISCAL": 48, "CERRO AZUL": 53, "CUSCO": 54, "PUNO": 56, "JULIACA": 58,
}
ALIAS_CIUDADES = {"NAZCA": "NASCA", "KM 48": "KM48", "CUZCO": "CUSCO"}

# Pago como lo registraba masivo.py: TARJETA DE CREDITO + DEPOSITO EN CTA y los
# 4 últimos dígitos de la operación (get-tipoPago / get-tarjetasCredito).
TIPO_PAGO_TARJETA = "03"
TARJETA_DEPOSITO_CTA = "0203"
MASCARA_TARJETA = "0000-0000-0000-"
TIPO_DOC_DNI = "01"
PAIS_PERU = {"id": 179, "nombre_es": "Perú", "nombre_en": "Peru", "nombre_fr": "Pérou",
             "iso2": "PE", "iso3": "PER", "phone_code": "51"}
# Valores fijos de grabar-venta que el bot también manda sin confirmar del todo
# (venta_jelaf.POR_VALIDAR): se copian igual para no inventar otros.
NACIONALIDAD = "PERUANA"
DESCUENTO_TIPO = "0"
CANAL_VENTA = 3

# Igual que masivo.py cuando JELAF no tiene la fecha de nacimiento (se usa para la edad).
FECHA_NAC_POR_DEFECTO = "01/01/1990"
# Documento genérico de JELAF para ventas sin documento ("RESERVA DE"): no es una persona.
DNI_GENERICO = "12345678"
INTENTOS_DE_ASIENTO = 5

LIMA = timezone(timedelta(hours=-5))   # Perú no tiene horario de verano


def hoy_lima() -> date:
    """La fecha que JELAF considera "hoy" (FechaLiq), aunque la PC tenga otra zona horaria."""
    return datetime.now(LIMA).date()


class ErrorJelaf(RuntimeError):
    """JELAF no respondió algo utilizable: no se sabe si la operación se hizo."""


class ErrorJelafRechazo(ErrorJelaf):
    """JELAF respondió y dijo que no (EsCorrecto=false): la operación NO se hizo."""


class SaltarFila(Exception):
    """Esta fila no se vende (motivo en el mensaje); el lote sigue."""


class DetenerLote(Exception):
    """Estado incierto en JELAF: no se sigue vendiendo hasta revisarlo a mano."""

    def __init__(self, resultado: "Resultado"):
        super().__init__(resultado.detalle)
        self.resultado = resultado


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def a_decimal(valor) -> Decimal:
    try:
        d = Decimal(str(valor if valor is not None else 0))
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return d.quantize(Decimal("0.01")) if d > 0 else Decimal("0")


_RE_HORA = re.compile(r"(\d{1,2})\s*:\s*(\d{2})(?:\s*:\s*\d{2})?\s*([AaPp])?\.?\s*[Mm]?\.?")


def minutos_del_dia(texto) -> int | None:
    """"10:30 PM", "22:30", "22:30:00", "10:30 p.m." → 1350. Así se compara la hora aunque se escriba distinto."""
    m = _RE_HORA.search(str(texto or ""))
    if not m:
        return None
    horas, minutos, sufijo = int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper()
    if sufijo == "P" and horas < 12:
        horas += 12
    elif sufijo == "A" and horas == 12:
        horas = 0
    if horas > 23 or minutos > 59:
        return None
    return horas * 60 + minutos


def sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def codigo_ciudad(nombre: str) -> int | None:
    limpio = " ".join(sin_tildes(str(nombre or "")).upper().split())
    limpio = ALIAS_CIUDADES.get(limpio, limpio)
    return CIUDADES_CODIGOS.get(limpio)


def numero_de_celda(celda: dict) -> str | None:
    """
    Número de asiento ("05") de una celda de ListaPlanoBus, o None si no es un
    asiento. El asiento LIBRE viene con NumeAsiento=0 y su número en "Tipo";
    las celdas que no son asientos traen letras en "Tipo" (VA pasillo, TV…).
    """
    try:
        numero = int(celda.get("NumeAsiento") or 0)
    except (TypeError, ValueError):
        numero = 0
    if numero <= 0:
        tipo = str(celda.get("Tipo") or "").strip()
        if not tipo.isdigit():
            return None
        numero = int(tipo)
    return f"{numero:02d}" if numero > 0 else None


def ocupacion(turno: dict) -> tuple[set[str], dict[str, str]]:
    """(asientos ocupados, {asiento: documento}). Ocupado = trae nombre, documento o FlagVenta."""
    ocupados, documentos = set(), {}
    for celda in turno.get("ListaPlanoBus") or []:
        if not isinstance(celda, dict):
            continue
        numero = numero_de_celda(celda)
        if numero is None:
            continue
        doc = str(celda.get("NumeroDocumento") or "").strip()
        if str(celda.get("Nombres") or "").strip() or doc or str(celda.get("FlagVenta") or "").strip():
            ocupados.add(numero)
            if doc:
                documentos[numero] = doc
    return ocupados, documentos


def precio_de_celda(celda: dict) -> Decimal:
    return a_decimal(celda.get("PrecioVenta") or celda.get("PrecioNormal"))


def problema_de_precio(turno: dict, celda: dict, precio: Decimal) -> str | None:
    """
    Por qué JELAF no dejaría vender este asiento a `precio` ("clave", "sin_minimo", "minimo", "maximo");
    None si se puede. Es validateRangePrice de la pantalla de venta (appVueVenta.js): solo con
    DescServicio "1" en el turno, bajar de la tarifa pide clave de autorización (no capturada). Si no,
    basta estar entre PrecioMinimo y PrecioMaximo, sin clave y con el mismo cuerpo de venta. La pantalla
    no valida un asiento sin mínimo o máximo; aquí eso no alcanza para bajar de la tarifa (falla cerrado).
    """
    normal = a_decimal(celda.get("PrecioNormal")) or precio_de_celda(celda)
    maximo = a_decimal(celda.get("PrecioMaximo"))
    if maximo and precio > maximo:
        return "maximo"
    if precio >= normal:
        return None
    if str(turno.get("DescServicio") or "0").strip() == "1":
        return "clave"
    minimo = a_decimal(celda.get("PrecioMinimo"))
    if not minimo:
        return "sin_minimo"
    return "minimo" if precio < minimo else None


def edad(fecha_ddmmyyyy: str, hoy: date) -> int:
    d, m, a = (int(x) for x in fecha_ddmmyyyy.split("/"))
    return hoy.year - a - ((hoy.month, hoy.day) < (m, d))


def fecha_valida(texto: str) -> bool:
    if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", texto or ""):
        return False
    d, m, a = (int(x) for x in texto.split("/"))
    try:
        date(a, m, d)
    except ValueError:
        return False
    return a > 1900


def ocultar_dni(dni: str) -> str:
    return "****" + dni[-4:] if len(dni) > 4 else "****"


def _dinero(valor: Decimal) -> str:
    return f"{Decimal(valor):.2f}"


def _lista_asientos(numeros) -> str:
    """"02, 05, 10": los asientos de un mensaje, de menor a mayor."""
    return ", ".join(sorted(numeros, key=int))


def _clave_viaje(f: Fila) -> tuple:
    """Lo que identifica el bus de una fila: misma ruta, fecha y hora."""
    return (f.codi_origen, f.codi_destino, f.fecha, f.minutos)


# --------------------------------------------------------------------------- #
# Cliente HTTP de JELAF
# --------------------------------------------------------------------------- #
class ClienteJelaf:
    """
    La sesión de un cajero de JELAF por HTTP. La identidad es la cookie
    ASP.NET_SessionId; si JELAF la vence, se vuelve a iniciar sesión UNA vez
    (nunca en grabar-venta). La clave y la cookie nunca se escriben en el log.
    """

    def __init__(self, usuario: str, password: str):
        self._usuario = usuario
        self._password = password
        self._http: requests.Session | None = None
        self._ultimo_login = 0.0
        self.cajero: dict | None = None
        self.empresa: dict | None = None
        self.correlativo: dict = {}

    def iniciar(self) -> None:
        """Login y datos fijos de cada venta (empresa, tipo de terminal)."""
        self._login()
        empresas = self._pedir("GET", "/base/get-empresas").get("Valor") or []
        self.empresa = empresas[0] if empresas and isinstance(empresas[0], dict) else None
        if not self.empresa:
            raise ErrorJelaf("JELAF no devolvió los datos de la empresa.")
        self.correlativo = self._pedir("POST", "/itinerarios/busca-correlativo", json={
            "CodiEmpresa": self.cajero.get("CodiEmpresa", 1), "FlagVenta": "V"}).get("Valor") or {}
        faltan = [k for k in ("CodiSucursal", "CodiPuntoVenta", "CodiUsuario", "Terminal", "Idcaja", "CodiEmpresa")
                  if self.cajero.get(k) in (None, "")]
        if faltan:
            raise ErrorJelaf(f"El login no trajo datos del cajero: {', '.join(faltan)}.")

    @property
    def terminal(self) -> int:
        return int(self.cajero["Terminal"])

    def _login(self) -> None:
        """Los mismos pasos que la página de login de JELAF."""
        if time.monotonic() - self._ultimo_login < PAUSA_MINIMA_ENTRE_LOGINS:
            raise ErrorJelaf("La sesión de JELAF no responde y se acaba de reintentar el login.")
        self._ultimo_login = time.monotonic()
        s = requests.Session()
        s.headers.update({
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/json;charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Authorization": AUTORIZACION_JELAF,
        })
        try:
            s.get(f"{URL_BASE}/Autenticacion", timeout=TIMEOUT_HTTP)
            r = s.get(f"{URL_BASE}/base/get-usuarios", params={"value": self._usuario}, timeout=TIMEOUT_HTTP)
            try:
                datos = r.json()
            except ValueError:
                datos = None
            opcion = _elegir_usuario(datos.get("Valor") if isinstance(datos, dict) else None, self._usuario)
            if opcion is None:
                raise ErrorJelafRechazo("El usuario no aparece en JELAF (o coincide con varios).")
            cuerpo = {
                "Codigo": str(opcion["id"]).strip(),
                "Nombre": str(opcion.get("label") or "").strip(),
                "Clave": self._password,
                "Sucursal": "0", "PuntoVenta": "0", "NomSucursal": "", "NomPuntoVenta": "",
                "Terminal": "", "MacAddress": "",
                "FechaLiq": hoy_lima().strftime("%d/%m/%Y"),   # otra fecha pediría clave de autorización
                "TurnoLiq": 0, "TerminalLiq": 0, "Panel481": False,
            }
            r = s.post(f"{URL_BASE}/login/post-usuario", data=json.dumps(cuerpo), timeout=TIMEOUT_HTTP)
            try:
                datos = r.json()
            except ValueError:
                datos = None
            if not isinstance(datos, dict) or not datos.get("EsCorrecto") or not isinstance(datos.get("Valor"), dict):
                mensaje = str(datos.get("Mensaje") or "")[:120] if isinstance(datos, dict) else f"HTTP {r.status_code}"
                raise ErrorJelafRechazo(f"JELAF rechazó el login: {mensaje}")
            if not s.cookies:
                raise ErrorJelaf("JELAF aceptó el login pero no entregó cookie de sesión.")
            s.get(f"{URL_BASE}/login/redirect", timeout=TIMEOUT_HTTP)
        except requests.RequestException as e:
            raise ErrorJelaf(f"JELAF no respondió durante el login ({type(e).__name__}).") from e
        self._http = s
        self.cajero = datos["Valor"]

    def _pedir(self, metodo: str, ruta: str, *, reintentar: bool = True,
               timeout: float = TIMEOUT_HTTP, **kwargs) -> dict:
        """`reintentar=False` en lo que no debe repetirse a ciegas (grabar-venta)."""
        for intento in (1, 2):
            try:
                r = self._http.request(metodo, f"{URL_BASE}{ruta}", timeout=timeout, **kwargs)
            except requests.RequestException as e:
                raise ErrorJelaf(f"JELAF no respondió ({type(e).__name__}).") from e
            try:
                if r.status_code in (401, 403):
                    raise ValueError("sesión rechazada")
                datos = r.json()
                if not isinstance(datos, dict):
                    raise ValueError("respuesta no es un objeto")
                return datos
            except ValueError:
                if intento == 1 and reintentar:
                    self._login()      # sesión vencida: JELAF contesta con su página de login
                    continue
                raise ErrorJelaf(f"JELAF devolvió una respuesta inesperada en {ruta} ({r.status_code}).")
        raise ErrorJelaf("Inalcanzable")

    @staticmethod
    def _exigir_correcto(datos: dict, que: str) -> dict:
        if not datos.get("EsCorrecto"):
            raise ErrorJelafRechazo(f"JELAF rechazó {que}: {str(datos.get('Mensaje') or '')[:200]}")
        return datos

    # Lectura ----------------------------------------------------------- #
    def buscar_itinerarios(self, codi_origen: int, codi_destino: int, fecha_jelaf: str) -> list[dict]:
        """Turnos de origen a destino, como la pantalla al elegir destino y "todos los turnos"."""
        hora = datetime.now(LIMA).strftime("%I:%M %p").lstrip("0")
        datos = self._pedir("POST", "/itinerarios/lista-itinerarios", json={
            "CodiOrigen": str(codi_origen), "CodiDestino": str(codi_destino), "CodiRuta": "0",
            "Hora": hora, "CodiServicio": 0, "NomDestino": "TODOS",
            "FechaViaje": fecha_jelaf, "SoloProgramados": False, "TodosTurnos": True,
        })
        viajes = datos.get("Valor")
        return [v for v in viajes if isinstance(v, dict)] if isinstance(viajes, list) else []

    def turno(self, viaje: dict) -> dict:
        """Programación, embarques y plano con precios de UN turno."""
        valor = self._pedir("POST", "/itinerarios/turnos", json=viaje).get("Valor")
        if not isinstance(valor, dict):
            raise ErrorJelaf("JELAF no devolvió el turno pedido.")
        return valor

    def consultar_usuario(self, documento: str) -> dict:
        return self._pedir("GET", "/itinerarios/consultar-usuario",
                           params={"tipoDoc": TIPO_DOC_DNI, "numeroDoc": documento})

    def consultar_promociones(self, datos: dict) -> None:
        """Las tres consultas que la pantalla hace al cargar el DNI (solo lectura)."""
        base = {"Tipo": datos["Tipo"], "Numero": datos["Numero"]}
        self._pedir("POST", "/promocion/consultar-usuario-nuevo",
                    json={"request": json.dumps({**base, "Fecha": datos["Fecha"]}, ensure_ascii=False)})
        self._pedir("POST", "/promocion/consultar-usuario-corporativo",
                    json={"request": json.dumps(base, ensure_ascii=False)})
        self._pedir("POST", "/promocion/consultar-usuario-Kilometraje", json={"request": json.dumps({
            "Origen": datos["Origen"], "Destino": datos["Destino"], "Servicio": datos["Servicio"],
            "Empresa": datos["Empresa"], **base, "Fecha": datos["Fecha"], "Usuario": datos["Usuario"],
            "Nombre": datos["Nombre"]}, ensure_ascii=False)})

    def consultar_empresa(self, ruc: str) -> dict:
        """Datos de una empresa por RUC, la llamada de la pantalla de venta al escribir el RUC (solo lectura)."""
        return self._pedir("GET", "/itinerarios/consultar-empresa", params={"rucContacto": ruc})

    def consultar_manifiesto(self, sucursal, programacion) -> dict:
        return self._pedir("POST", "/itinerarios/consultaManifiestoProgramacion",
                           json={"Suc": str(sucursal), "Prog": int(programacion)})

    def acceso_usuario_modulo(self) -> dict:
        return self._pedir("GET", "/base/get-acceso-usuario-modulo")

    # Escritura --------------------------------------------------------- #
    def bloquear_asiento(self, cuerpo: dict) -> int:
        datos = self._exigir_correcto(self._pedir("POST", "/itinerarios/bloquearAsiento", json=cuerpo),
                                      "el bloqueo del asiento")
        try:
            return int(datos.get("Valor"))
        except (TypeError, ValueError) as e:
            raise ErrorJelaf("JELAF no devolvió el id del bloqueo.") from e

    def liberar_arreglo(self, ids: list[int]) -> None:
        self._exigir_correcto(self._pedir("POST", "/itinerarios/liberarArregloAsientos", json={
            "request": json.dumps({"Terminal": self.terminal, "arregloIDS": [str(i) for i in ids]})}),
            "liberar los asientos")

    def grabar_pasajeros(self, clientes: list[dict]) -> None:
        self._exigir_correcto(self._pedir("POST", "/itinerarios/grabar-pasajero", json={
            "request": json.dumps(clientes, ensure_ascii=False)}), "los datos del pasajero")

    def grabar_venta(self, venta: dict) -> dict:
        """EMITE el comprobante electrónico. Sin reintento: si falla, se concilia contra el plano."""
        datos = self._pedir("POST", "/itinerarios/grabar-venta", reintentar=False, timeout=45,
                            json={"request": json.dumps(venta, ensure_ascii=False)})
        return self._exigir_correcto(datos, "la venta").get("Valor") or {}

    def convertir_venta_base64(self, cuerpo: dict) -> None:
        self._exigir_correcto(self._pedir("POST", "/itinerarios/convertir-venta-to-base64", reintentar=False,
                                          timeout=45, json={"request": json.dumps(cuerpo, ensure_ascii=False)}),
                              "el comprobante")

    def grabar_log(self, mensaje: str) -> None:
        self._pedir("POST", "/itinerarios/grabar-log", reintentar=False,
                    json={"request": json.dumps({"Mensaje": mensaje[:200]}, ensure_ascii=False)})


def _elegir_usuario(opciones, usuario: str) -> dict | None:
    """Coincidencia exacta por código o nombre; si no, solo una respuesta única (otro usuario vendería con su caja)."""
    if not isinstance(opciones, list):
        return None
    validas = [o for o in opciones if isinstance(o, dict) and str(o.get("id") or "").strip()]
    buscado = usuario.strip().upper()
    for o in validas:
        if buscado in (str(o.get("id")).strip().upper(), str(o.get("label") or "").strip().upper()):
            return o
    return validas[0] if len(validas) == 1 else None


# --------------------------------------------------------------------------- #
# Cuerpos de las llamadas (copiados de venta_jelaf.py del bot)
# --------------------------------------------------------------------------- #
@dataclass
class Pasajero:
    documento: str
    nombres: str
    paterno: str
    materno: str
    fecha_nacimiento: str     # DD/MM/YYYY
    sexo: str                 # "M" | "F"
    telefono: str
    id_cliente: int = 0


def nombre_para_jelaf(p: Pasajero) -> str:
    """JELAF parte `Nombre` por comas (NOMBRES,PATERNO,MATERNO); con espacios la venta queda sin nombre."""
    def limpio(x: str) -> str:
        return " ".join(str(x or "").split()).upper()
    return f"{limpio(p.nombres)},{limpio(p.paterno)},{limpio(p.materno)}"


def fecha_programacion(turno: dict, fecha_viaje_jelaf: str) -> str:
    valor = str(turno.get("FechaProgramacion") or "")[:10]
    return valor if re.fullmatch(r"\d{2}/\d{2}/\d{4}", valor) else fecha_viaje_jelaf


def cuerpo_bloqueo(turno: dict, fecha_viaje_jelaf: str, numero: str) -> dict:
    return {
        "CodiProgramacion": int(turno.get("CodiProgramacion") or 0),
        "NroViaje": int(turno.get("NroViaje") or 0),
        "CodiOrigen": str(turno.get("CodiOrigen")),
        "CodiDestino": str(turno.get("CodiDestino")),
        "NumeAsiento": f"{int(numero):02d}",
        "FechaProgramacion": fecha_programacion(turno, fecha_viaje_jelaf),
        "Precio": 0,
    }


def cliente_para_jelaf(p: Pasajero, hoy: date, factura: Facturacion | None = None) -> dict:
    """grabar-pasajero; con factura la ficha lleva RUC y razón social, igual que venta_jelaf.cliente_para_jelaf."""
    return {
        "IdCliente": int(p.id_cliente or 0),
        "TipoDoc": TIPO_DOC_DNI,
        "NumeroDoc": p.documento,
        "NombreCliente": p.nombres.upper(),
        "ApellidoPaterno": p.paterno.upper(),
        "ApellidoMaterno": (p.materno or "").upper(),
        "FechaNacimiento": p.fecha_nacimiento,
        "Edad": str(edad(p.fecha_nacimiento, hoy)),
        "Telefono": p.telefono or "",
        "Sexo": p.sexo,
        "RucContacto": factura.ruc if factura else "",
        "RazonSocial": factura.razon_social.upper() if factura else "",
        "Direccion": factura.direccion.upper() if factura else "",
        "Correo": "",
        "ObjCodTelefono": dict(PAIS_PERU),
    }


def _primero(lista) -> dict:
    return lista[0] if isinstance(lista, list) and lista and isinstance(lista[0], dict) else {}


def cuerpo_venta(*, turno: dict, cajero: dict, empresa: dict, correlativo: dict, numero: str,
                 precio: Decimal, precio_normal: Decimal, nivel: int, p: Pasajero, ultimos4: str,
                 fecha_viaje_jelaf: str, hoy: date, factura: Facturacion | None = None) -> dict:
    """
    grabar-venta de UN asiento (boleta o, con `factura`, factura; pago con depósito en cuenta), en el orden
    capturado. Con factura solo cambian RucCliente, NomEmpresaRuc y DirEmpresaRuc (como venta_jelaf.item_venta):
    CodiDocumento y Tipo siguen vacíos y JELAF elige la serie de factura por el RUC.
    """
    embarque = _primero(turno.get("ListaEmbarques"))
    arribo = _primero(turno.get("ListaArribos"))
    if not embarque or not arribo:
        raise SaltarFila("El turno no trae embarque/arribo.")
    digitos = re.sub(r"\D", "", ultimos4 or "")[-4:].rjust(4, "0")
    item = {
        "CodiEmpresa": str(turno.get("CodiEmpresa")),
        "CodiOficina": cajero["CodiSucursal"],
        "CodiPuntoVenta": cajero["CodiPuntoVenta"],
        "CodiOrigen": str(turno.get("CodiOrigen")),
        "CodiDestino": str(turno.get("CodiDestino")),
        "CodiProgramacion": int(turno.get("CodiProgramacion") or 0),
        "RucCliente": factura.ruc if factura else "",
        "NumeAsiento": str(int(numero)),
        "FlagVenta": "V",
        "PrecioVenta": _dinero(precio),
        "Nombre": nombre_para_jelaf(p),
        "Edad": str(edad(p.fecha_nacimiento, hoy)),
        "Telefono": p.telefono or "",
        "CodiUsuario": cajero["CodiUsuario"],
        "Dni": p.documento,
        "NomUsuario": cajero.get("Nombre") or "",
        "TipoDocumento": TIPO_DOC_DNI,
        "CodiDocumento": "",
        "Tipo": "",
        "Sexo": p.sexo,
        "TipoPago": TIPO_PAGO_TARJETA,
        "FechaViaje": fecha_viaje_jelaf,
        "HoraViaje": turno.get("HoraProgramacion") or turno.get("HoraPartida"),
        "Nacionalidad": NACIONALIDAD,
        "CodiServicio": str(turno.get("CodiServicio")),
        "CodiEmbarque": embarque.get("CodiPuntoVenta"),
        "CodiArribo": arribo.get("CodiPuntoVenta"),
        "HoraEmbarque": embarque.get("Hora"),
        "NivelAsiento": nivel,
        "CodiTerminal": f"{int(cajero['Terminal']):03d}",
        "NomOficina": cajero.get("NomSucursal") or "",
        "NomPuntoVenta": cajero.get("NomPuntoVenta") or "",
        "NomDestino": turno.get("NomDestino") or "",
        "NomEmpresaRuc": factura.razon_social.upper() if factura else "",
        "DirEmpresaRuc": factura.direccion.upper() if factura else "",
        "NomServicio": turno.get("NomServicio") or "",
        "NomOrigen": turno.get("NomOrigen") or "",
        "NroViaje": int(turno.get("NroViaje") or 0),
        "FechaProgramacion": fecha_programacion(turno, fecha_viaje_jelaf),
        "HoraProgramacion": turno.get("HoraProgramacion") or turno.get("HoraPartida"),
        "CodiBus": turno.get("CodiBus"),
        "CodiSucursal": str(turno.get("CodiSucursal")),
        "CodiRuta": str(turno.get("CodiRuta")),
        "CodiTarjetaCredito": TARJETA_DEPOSITO_CTA,
        "NumeTarjetaCredito": MASCARA_TARJETA + digitos,
        "NumeOperacionTarj": "",
        "SerieNC": "", "NumeroNC": "", "CodiZona": "", "Direccion": "", "Observacion": "",
        "DepositoCuenta": {},
        "DirEmbarque": embarque.get("Lugar") or "",
        "PrecioNormal": _dinero(precio_normal),
        "PrecioMinimo": "0.00",
        "ValidadorDescuento": False,
        "ObservacionDescuento": "",
        "ValidadorDescuentoControl": False,
        "DescuentoTipoDC": DESCUENTO_TIPO,
        "ImporteDescuentoDC": "0.00",
        "ImporteDescontadoDC": "0.00",
        "AutorizadoDC": "",
        "ListObjAcompaniante": [],
        "IngresoManualPasajes": False,
        "EstadoAsiento": "N",
        "NomEmpresa": empresa.get("label") or "",
        "RucEmpresa": empresa.get("Ruc") or "",
        "DireccionEmpresa": empresa.get("Direccion") or "",
        "ElectronicoEmpresa": empresa.get("Electronico") or "",
        "TipoTerminalElectronico": correlativo.get("TipoTerminalElectronico") or "",
        "TipoImpresora": str(correlativo.get("TipoImpresora") or ""),
        "CodiComida": "",
        "DirArribo": arribo.get("Lugar") or "",
        "Concepto": "",
        "FechaAbierta": False,
        "Fecha_liq": cajero.get("FechaLiq") or "",
        "TurnoLiq": cajero.get("TurnoLiq", 0),
        "TerminalLiq": cajero.get("TerminalLiq", 0),
        "AsientoPromo": None,
        "SwClienteNuevo": "",
        "Correo": "",
        "TipoVenta_": "",
        "NroVale": "",
        "Marcado": False,
        "Id_CCaja": cajero["Idcaja"],
        "EsClienteFrecuente": False,
        "CodAutorizadoDC": 0,
        "ObservacionDC": "",
    }
    embarques = [{"CodiPuntoVenta": e.get("CodiPuntoVenta"), "Lugar": e.get("Lugar"), "Hora": e.get("Hora")}
                 for e in (turno.get("ListaEmbarques") or []) if isinstance(e, dict)]
    return {
        "Listado": [item],
        "FlagVenta": "V",
        "CodiRutaConcatenado": "",
        "MacAddress": None,
        "ListaEmbarques": embarques,
        "UsrCodiEmpresa": cajero["CodiEmpresa"],
        "UsrCodiSucursal": cajero["CodiSucursal"],
        "UsrCodiPuntoVenta": cajero["CodiPuntoVenta"],
        "id_puerta": 0,
        "TurnoLiq": cajero.get("TurnoLiq", 0),
        "TerminalLiq": cajero.get("TerminalLiq", 0),
        "JsonPinpad": "",
        "UsrTerminal": cajero["Terminal"],
        "UsrCod": cajero["CodiUsuario"],
        "CanalVenta": CANAL_VENTA,
    }


def cuerpo_comprobante(valor_venta: dict, cajero: dict) -> dict:
    """convertir-venta-to-base64 como lo arma la pantalla de venta después de grabar-venta."""
    terminal = cajero.get("Terminal")
    items = []
    for v in valor_venta.get("ListaVentasRealizadas") or []:
        if not isinstance(v, dict):
            continue
        items.append({
            **v,
            "UsuarioNombre": v.get("UsuarioNombre") or cajero.get("Nombre") or "",
            "UsuarioNomOficina": v.get("UsuarioNomOficina") or cajero.get("NomSucursal") or "",
            "UsuarioCodTerminal": v.get("UsuarioCodTerminal")
            or (f"{int(terminal):03d}" if terminal not in (None, "") else ""),
            "UsuarioNomPVenta": v.get("UsuarioNomPVenta") or cajero.get("NomPuntoVenta") or "",
            "verDireccionEmbarque_EnCuadrePDF": False,
            "verDireccionDesembarque_EnCuadrePDF": False,
            "verPaseDeEmbarque": False,
            "ocultarQRTerminosYCondiciones": False,
        })
    return {"ListaVentasRealizadas": items, "TipoImpresion": "Impresion", "CodiRutaConcatenado": "",
            "TurnoLiq": cajero.get("TurnoLiq", 0), "TerminalLiq": cajero.get("TerminalLiq", 0)}


# --------------------------------------------------------------------------- #
# Filas del Excel
# --------------------------------------------------------------------------- #
@dataclass
class Fila:
    numero_excel: int          # fila en Excel (la 1 es la cabecera)
    origen: str
    destino: str
    codi_origen: int
    codi_destino: int
    fecha: str                 # DD/MM/YYYY
    hora: str
    minutos: int
    dni: str
    nombres: str
    paterno: str
    materno: str
    sexo: str
    precio: Decimal | None
    operacion: str             # "" si la celda está vacía (cuerpo_venta completa con ceros)
    ruc: str = ""              # con RUC la fila es FACTURA; sin RUC, boleta
    razon_social: str = ""
    direccion: str = ""
    asiento: str = ""          # solo «bus completo»: "05"; "" si la columna ASIENTO no trae valor

    @property
    def nombre(self) -> str:
        return " ".join(x for x in (self.nombres, self.paterno) if x) or "(sin nombre en el Excel)"


@dataclass
class Resultado:
    estado: str = "NO PROCESADO"   # EMITIDO, SIMULADO, SALTADO, RECHAZADO, ERROR, REVISAR
    asiento: str = ""
    precio: str = ""
    boleto: str = ""
    link: str = ""
    detalle: str = ""
    comprobante: str = ""          # "FACTURA" | "BOLETA" en EMITIDO y SIMULADO; en los demás estados queda vacío


# --------------------------------------------------------------------------- #
# Plan de «bus completo» (lo arma preparar_bus leyendo JELAF; no escribe nada)
# --------------------------------------------------------------------------- #
@dataclass
class AsientoPlan:
    fila: Fila
    pasajero: Pasajero          # de _pasajero(f): ficha de JELAF o datos del Excel
    numero: str                 # "05"
    precio: Decimal             # lo que se cobra (tarifa, pactado o el PRECIO de la fila)
    precio_normal: Decimal      # PrecioNormal del plano
    nivel: int


@dataclass
class PlanBus:
    viaje: dict                 # cuerpo de /turnos (de _viaje)
    factura: Facturacion | None # None = boleta (el bus no trae RUC)
    asientos: list[AsientoPlan] # en el orden de las filas del Excel
    total: Decimal
    por_operacion: list[dict]   # [{"operacion": str completo, "asientos": int, "monto": Decimal}], orden de aparición
    avisos: list[str]


class PlanInvalido(Exception):
    """El bus completo no se puede emitir: todos los motivos juntos, para corregirlos de una vez."""

    def __init__(self, errores: list[str]):
        super().__init__(" ".join(errores))
        self.errores = errores


def _texto(fila: dict, columna: str) -> str:
    valor = fila.get(columna)
    if valor is None or (isinstance(valor, float) and valor != valor):   # NaN
        return ""
    texto = str(valor).strip()
    return "" if texto.lower() in ("nan", "nat", "none") else texto


def _mayusculas(texto: str) -> str:
    """Espacios colapsados y en mayúsculas, como JELAF guarda los nombres."""
    return " ".join(texto.split()).upper()


def _fecha_de_celda(valor) -> str | None:
    """Fecha del Excel (fecha real o texto YYYY-MM-DD / DD/MM/YYYY) → DD/MM/YYYY."""
    if isinstance(valor, (datetime, date)):
        return valor.strftime("%d/%m/%Y")
    texto = str(valor or "").strip().split(" ")[0]
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", texto)
    if m:
        texto = f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", texto)
    if not m:
        return None
    texto = f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}"
    return texto if fecha_valida(texto) else None


def normalizar_cabecera(columna) -> str:
    """Cabecera en mayúsculas, sin tildes ni espacios sobrantes ("Dni " → "DNI")."""
    return " ".join(sin_tildes(str(columna)).upper().split())


def normalizar_filas(registros: list[dict]) -> list[dict]:
    return [{normalizar_cabecera(k): v for k, v in r.items()} for r in registros]


def leer_fila(numero_excel: int, fila: dict) -> Fila:
    """Valida y convierte una fila. SaltarFila con el motivo si no se puede vender."""
    origen, destino = _texto(fila, "ORIGEN"), _texto(fila, "DESTINO")
    codi_origen, codi_destino = codigo_ciudad(origen), codigo_ciudad(destino)
    if codi_origen is None:
        raise SaltarFila(f"Origen desconocido: {origen!r}.")
    if codi_destino is None:
        raise SaltarFila(f"Destino desconocido: {destino!r}.")
    if codi_origen == codi_destino:
        raise SaltarFila("Origen y destino son la misma ciudad.")
    fecha = _fecha_de_celda(fila.get("FECHA"))
    if fecha is None:
        raise SaltarFila(f"Fecha inválida: {_texto(fila, 'FECHA')!r} (usar DD/MM/AAAA).")
    hora = _texto(fila, "HORA")
    minutos = minutos_del_dia(hora)
    if minutos is None:
        raise SaltarFila(f"Hora inválida: {hora!r}.")
    dni = _texto(fila, "DNI").split(".")[0]
    # Excel guarda el DNI como número y le quita los ceros de adelante.
    if dni.isdigit() and len(dni) < 8:
        dni = dni.zfill(8)
    if not re.fullmatch(r"\d{8}", dni):
        raise SaltarFila(f"DNI inválido: {dni!r} (deben ser 8 dígitos).")
    if dni == DNI_GENERICO:
        raise SaltarFila("DNI genérico de JELAF (12345678): no es un pasajero.")
    precio_texto = _texto(fila, "PRECIO")
    try:
        precio = Decimal(precio_texto).quantize(Decimal("0.01")) if precio_texto else None
    except InvalidOperation:
        raise SaltarFila(f"Precio inválido: {precio_texto!r}.") from None
    # El RUC se lee como el DNI: Excel lo guarda como número ("20000000001.0").
    ruc = _texto(fila, "RUC").split(".")[0]
    if ruc and not ruc_valido(ruc):
        raise SaltarFila(f"RUC inválido: {ruc!r} (11 dígitos de SUNAT).")
    # Excel guarda el asiento como número ("5.0"); solo se acepta un entero de 1 a 99.
    asiento_texto = _texto(fila, "ASIENTO")
    asiento = ""
    if asiento_texto:
        m = re.fullmatch(r"(\d{1,2})(\.0*)?", asiento_texto)
        if not m or not 1 <= int(m.group(1)) <= 99:
            raise SaltarFila(f"Asiento inválido: {asiento_texto!r}.")
        asiento = f"{int(m.group(1)):02d}"
    return Fila(
        numero_excel=numero_excel, origen=origen.upper(), destino=destino.upper(),
        codi_origen=codi_origen, codi_destino=codi_destino, fecha=fecha, hora=hora, minutos=minutos,
        dni=dni, nombres=_texto(fila, "NOMBRES").upper(), paterno=_texto(fila, "PATERNO").upper(),
        materno=_texto(fila, "MATERNO").upper(),
        sexo="F" if _texto(fila, "SEXO").upper() == "F" else "M",
        precio=precio if precio and precio > 0 else None,
        operacion=_texto(fila, "OPERACION").split(".")[0],
        ruc=ruc, razon_social=_mayusculas(_texto(fila, "RAZON_SOCIAL")),
        direccion=_mayusculas(_texto(fila, "DIRECCION")), asiento=asiento,
    )


# --------------------------------------------------------------------------- #
# Proceso del lote
# --------------------------------------------------------------------------- #
class ProcesadorMasivo:
    """
    Vende las filas de a una, en orden. `preguntar_precio(fila, asiento,
    precio_jelaf)` devuelve el precio que escribió el operador (Decimal) o
    None para saltar la fila. `detener` se revisa ANTES de cada fila: nunca se
    corta una venta a la mitad.
    """

    def __init__(self, jelaf: ClienteJelaf, *, simulacion: bool, log, preguntar_precio,
                 detener: threading.Event, hoy=hoy_lima, emision=None):
        self.jelaf = jelaf
        # Contexto que se toma para vender un asiento (el candado de emisión del bot).
        self.emision = emision or nullcontext
        self.simulacion = simulacion
        self.log = log
        self.preguntar_precio = preguntar_precio
        self.detener = detener
        self.hoy = hoy
        self._viajes: dict[tuple, dict] = {}
        # Por viaje: si el plano está cerrado a la venta web. Aparte del dict del viaje, que es el cuerpo de /turnos.
        self._cerrado_web: dict[tuple, bool] = {}
        # Por programación: asientos y DNIs vendidos (o simulados) en este lote.
        self._tomados: dict[int, set[str]] = {}
        self._dnis: dict[int, set[str]] = {}
        # Por RUC: lo que JELAF respondió en consultar-empresa ({} si no lo conoce). Una consulta por RUC en todo el lote.
        self._empresas: dict[str, dict] = {}
        # Bus completo: True si emitir_bus cortó porque JELAF no dejó apartar un asiento o la programación
        # estaba cerrada (no se emitió nada).
        # Señal explícita: «todas las filas en ERROR» también pasa si fallan las ventas de a una.
        self.bus_abortado = False

    def procesar(self, filas: list[Fila | Resultado]) -> list[Resultado]:
        # Atributo y no variable local: si algo revienta afuera, la ventana igual
        # guarda lo ya emitido en el Excel de resultados.
        self.resultados = resultados = [f if isinstance(f, Resultado) else Resultado() for f in filas]
        for i, fila in enumerate(filas):
            if isinstance(fila, Resultado):
                continue
            if self.detener.is_set():
                self.log("⏹ Detenido por el usuario. Las filas que faltan quedan como NO PROCESADO.")
                break
            self.log(f"--- Fila {fila.numero_excel}: {fila.nombre} (DNI {ocultar_dni(fila.dni)}) ---")
            try:
                resultados[i] = self._vender(fila)
            except SaltarFila as e:
                resultados[i] = Resultado(estado="SALTADO", detalle=str(e))
            except ErrorJelafRechazo as e:
                resultados[i] = Resultado(estado="RECHAZADO", detalle=str(e))
            except ErrorJelaf as e:
                resultados[i] = Resultado(estado="ERROR", detalle=str(e))
            except DetenerLote as e:
                resultados[i] = e.resultado
                self.log(f"🛑 {e.resultado.detalle}")
                self.log("🛑 Lote DETENIDO: revisar en JELAF antes de volver a correr el Excel.")
                break
            except Exception as e:
                # Error de programa: no se sabe en qué paso quedó la venta.
                resultados[i] = Resultado(estado="REVISAR", detalle=f"Error inesperado ({type(e).__name__}: {e}).")
                self.log(f"🛑 {resultados[i].detalle} Lote DETENIDO: revisar esta fila en JELAF.")
                break
            self._log_resultado(resultados[i])
        return resultados

    # Viaje -------------------------------------------------------------- #
    def _viaje(self, f: Fila) -> dict:
        """El cuerpo de /turnos del bus pedido. Solo vale UN turno a esa hora y en ese sentido."""
        clave = _clave_viaje(f)
        if clave in self._viajes:
            return self._viajes[clave]
        listado = self.jelaf.buscar_itinerarios(f.codi_origen, f.codi_destino, f.fecha)
        candidatos = []
        for v in listado:
            # Con destino en la búsqueda JELAF devuelve los códigos del tramo; un
            # turno con otro CodiDestino vendería otro tramo (y otro precio).
            if str(v.get("CodiDestino")) != str(f.codi_destino):
                continue
            if minutos_del_dia(v.get("HoraPartida") or v.get("HoraSalida")) != f.minutos:
                continue
            if str(v.get("ProgramacionCerrada") or "0").strip() in ("1", "2"):
                raise SaltarFila("La empresa bloqueó ese turno en JELAF.")
            viaje = {
                "CodiEmpresa": int(v.get("CodiEmpresa") or 1), "CodiOrigen": int(v.get("CodiOrigen") or 0),
                "CodiDestino": int(v.get("CodiDestino") or 0), "CodiSucursal": int(v.get("CodiSucursal") or 0),
                "CodiRuta": int(v.get("CodiRuta") or 0), "CodiPuntoVenta": int(v.get("CodiPuntoVenta") or 0),
                "CodiServicio": int(v.get("CodiServicio") or 0), "FechaViaje": f.fecha,
                "HoraViaje": v.get("HoraPartida") or v.get("HoraSalida") or "",
            }
            if self._va_en_sentido(viaje, f):
                # Misma regla que api_ventas._motivo_cierre: sin el campo, el plano está abierto a la web.
                candidatos.append((viaje, v.get("PlanoCerradoWeb") in (True, "1", 1, "true", "True")))
        if not candidatos:
            horas = sorted({str(v.get("HoraPartida") or v.get("HoraSalida") or "?") for v in listado})
            raise SaltarFila(f"No hay turno {f.origen}→{f.destino} el {f.fecha} a las {f.hora}. "
                             f"Turnos ese día: {', '.join(horas) or 'ninguno'}.")
        if len(candidatos) > 1:
            raise SaltarFila(f"Hay {len(candidatos)} turnos {f.origen}→{f.destino} a las {f.hora}: "
                             "no se adivina cuál (vender a mano).")
        self._viajes[clave], self._cerrado_web[clave] = candidatos[0]
        return self._viajes[clave]

    def _va_en_sentido(self, viaje: dict, f: Fila) -> bool:
        """
        JELAF, al buscar un tramo, también devuelve buses que pasan por las dos
        paradas al revés. Las paradas del turno vienen en orden: si el destino
        está antes que el origen, ese bus no sirve. Sin lista de paradas no se descarta.
        """
        paradas = []
        for p in self.jelaf.turno(viaje).get("ListaDestinosRutaParaPdfUsuario") or []:
            try:
                paradas.append(int(p.get("CodiSucursal")))
            except (TypeError, ValueError, AttributeError):
                continue
        if f.codi_origen in paradas and f.codi_destino in paradas:
            return paradas.index(f.codi_origen) < paradas.index(f.codi_destino)
        return True

    # Asiento y precio ---------------------------------------------------- #
    def _elegir_asiento(self, f: Fila, turno: dict, descartados: set[str],
                        precios_manuales: dict) -> tuple[str, dict, Decimal]:
        """
        Primer asiento libre con el PRECIO del Excel. Si ninguno lo tiene (en un
        mismo bus hay asientos de S/ 60, 70 y 80), el primero libre donde JELAF
        acepte ese precio (problema_de_precio). Si tampoco, o la fila no trae
        precio, el primero libre y se le pregunta el precio al operador.
        """
        prog = int(turno.get("CodiProgramacion") or 0)
        ocupados, _ = ocupacion(turno)
        libres = []
        for celda in turno.get("ListaPlanoBus") or []:
            if not isinstance(celda, dict):
                continue
            numero = numero_de_celda(celda)
            if (numero is None or numero in ocupados or numero in descartados
                    or numero in self._tomados.get(prog, set()) or precio_de_celda(celda) <= 0):
                continue
            libres.append((numero, celda))
        libres.sort(key=lambda x: int(x[0]))
        if not libres:
            raise SaltarFila("No quedan asientos libres en el bus.")
        if f.precio is not None:
            for numero, celda in libres:
                if precio_de_celda(celda) == f.precio:
                    return numero, celda, f.precio
            for numero, celda in libres:
                if problema_de_precio(turno, celda, f.precio) is None:
                    return numero, celda, f.precio
        numero, celda = libres[0]
        precio_jelaf = precio_de_celda(celda)
        if precio_jelaf not in precios_manuales:
            excel = f"S/ {f.precio}" if f.precio is not None else "vacío"
            self.log(f"⚠️ PRECIO del Excel ({excel}) distinto al de JELAF (S/ {precio_jelaf}, asiento {numero}).")
            precios_manuales[precio_jelaf] = self.preguntar_precio(f, numero, precio_jelaf)
        manual = precios_manuales[precio_jelaf]
        if manual is None:
            raise SaltarFila(f"Precio del Excel distinto al de JELAF (S/ {precio_jelaf}); el operador la saltó.")
        problema = problema_de_precio(turno, celda, manual)
        if problema is None:
            return numero, celda, manual
        normal = a_decimal(celda.get("PrecioNormal")) or precio_jelaf
        raise SaltarFila({
            # La llamada de la clave no está capturada: mandar el precio sin ella sería inventar.
            "clave": f"Precio S/ {manual} menor al normal S/ {normal}: este servicio pide la clave de "
                     "descuento de JELAF.",
            "sin_minimo": f"Precio S/ {manual} menor al normal S/ {normal} y JELAF no trae precio mínimo para "
                          "ese asiento.",
            "minimo": f"Precio S/ {manual} menor al mínimo de JELAF (S/ {a_decimal(celda.get('PrecioMinimo'))}).",
            "maximo": f"Precio S/ {manual} mayor al máximo de JELAF (S/ {a_decimal(celda.get('PrecioMaximo'))}).",
        }[problema])

    # Pasajero ------------------------------------------------------------ #
    def _pasajero(self, f: Fila) -> Pasajero:
        """Datos de la ficha de JELAF si existe (como el autocompletado de la pantalla); si no, los del Excel."""
        ficha = {}
        try:
            datos = self.jelaf.consultar_usuario(f.dni)
            if datos.get("EsCorrecto") and isinstance(datos.get("Valor"), dict):
                ficha = datos["Valor"]
        except ErrorJelaf as e:
            self.log(f"No se pudo consultar el DNI en JELAF ({e}); se usan los datos del Excel.")
        nombres = str(ficha.get("NombreCliente") or "").strip().upper()
        paterno = str(ficha.get("ApellidoPaterno") or "").strip().upper()
        materno = str(ficha.get("ApellidoMaterno") or "").strip().upper()
        if not nombres or nombres.startswith("RESERVA"):
            nombres, paterno, materno = f.nombres, f.paterno, f.materno
        if not nombres or not paterno:
            raise SaltarFila("El DNI no tiene ficha en JELAF y faltan NOMBRES o PATERNO en el Excel.")
        nacimiento = str(ficha.get("FechaNacimiento") or "").strip()[:10]
        telefono = re.sub(r"\D", "", str(ficha.get("Telefono") or ""))
        try:
            id_cliente = int(ficha.get("IdCliente") or 0)
        except (TypeError, ValueError):
            id_cliente = 0
        return Pasajero(
            documento=f.dni, nombres=nombres, paterno=paterno, materno=materno,
            fecha_nacimiento=nacimiento if fecha_valida(nacimiento) else FECHA_NAC_POR_DEFECTO,
            sexo=f.sexo, telefono=telefono if re.fullmatch(r"9\d{8}", telefono) else "",
            id_cliente=id_cliente,
        )

    # Factura ------------------------------------------------------------- #
    def _facturacion(self, f: Fila) -> Facturacion | None:
        """
        None (boleta) si la fila no trae RUC. Con RUC: razón social y dirección del Excel y, si faltan, las
        de JELAF (como al escribir el RUC en la pantalla). Sin razón social de ninguna parte se salta la fila
        ANTES de apartar el asiento. Una respuesta incorrecta, un error o una razón social vacía de JELAF
        cuentan como RUC desconocido, y se recuerdan para no volver a preguntar por el mismo RUC.
        """
        if not f.ruc:
            return None
        empresa = self._empresa(f.ruc)
        razon_social = f.razon_social or _mayusculas(str(empresa.get("RazonSocial") or ""))
        if not razon_social:
            raise SaltarFila("JELAF no conoce el RUC y el Excel no trae RAZON_SOCIAL.")
        direccion = f.direccion or _mayusculas(str(empresa.get("Direccion") or ""))
        self.log(f"🧾 Factura a RUC {ocultar_dni(f.ruc)}")     # sin razón social en el log
        return Facturacion(ruc=f.ruc, razon_social=razon_social, direccion=direccion)

    def _empresa(self, ruc: str) -> dict:
        """Lo que JELAF sabe del RUC ({} si no lo conoce o no respondió). Una sola consulta por RUC en todo el lote."""
        if ruc not in self._empresas:
            empresa: dict = {}
            try:
                datos = self.jelaf.consultar_empresa(ruc)
                valor = datos.get("Valor") if datos.get("EsCorrecto") else None
                if isinstance(valor, dict) and _mayusculas(str(valor.get("RazonSocial") or "")):
                    empresa = valor
            except ErrorJelaf as e:
                # Texto neutro: en el modo normal los datos vienen del Excel y en «bus completo», de la página.
                self.log(f"No se pudo consultar el RUC {ocultar_dni(ruc)} en JELAF ({e}); se usan solo la "
                         "razón social y la dirección escritas.")
            self._empresas[ruc] = empresa
        return self._empresas[ruc]

    # Bus completo -------------------------------------------------------- #
    def preparar_bus(self, filas: list[Fila], *, ruc: str, razon_social: str, direccion: str,
                     precio_pactado: Decimal | None, precio_excel: bool = False) -> PlanBus:
        """
        Plan de un bus completo para una delegación (con `ruc`, factura; sin él, boleta), SOLO leyendo
        JELAF: lista-itinerarios, turnos, consultar-usuario y consultar-empresa. Nada se bloquea ni se graba
        aquí; la emisión usa este plan después. `validar_bus` ya garantizó un solo viaje, sin DNI ni
        asientos repetidos y con OPERACION. Todos los motivos se juntan en un solo PlanInvalido, para
        que el operador corrija el Excel de una vez; solo un viaje que no se encuentra corta antes,
        porque sin plano no hay nada más que revisar.
        """
        try:
            viaje = self._viaje(filas[0])
        except SaltarFila as e:
            raise PlanInvalido([str(e)]) from None
        errores: list[str] = []
        # Un solo plano para todo el plan: asignación, ocupados y precios salen de la misma foto.
        turno = self.jelaf.turno(viaje)
        if str(turno.get("Xcierre") or "0").strip() == "1":
            errores.append("La programación está cerrada en JELAF.")
        ocupados, documentos = ocupacion(turno)
        libres: dict[str, dict] = {}
        for celda in turno.get("ListaPlanoBus") or []:
            if not isinstance(celda, dict):
                continue
            numero = numero_de_celda(celda)
            # Mismo criterio que _elegir_asiento: un asiento sin precio no se vende.
            if numero is None or numero in ocupados or precio_de_celda(celda) <= 0:
                continue
            libres.setdefault(numero, celda)

        # Primero los asientos que pide el Excel; después el resto, en orden, a los libres de menor a mayor.
        asignados: dict[int, str] = {}
        pedidos_vistos: set[str] = set()
        for i, f in enumerate(filas):
            if not f.asiento:
                continue
            # validar_bus ya lo ataja; si igual llega, el asiento queda para la primera fila y nunca para dos.
            if f.asiento in pedidos_vistos:
                errores.append(f"Fila {f.numero_excel}: el asiento {f.asiento} ya lo pidió otra fila.")
                continue
            pedidos_vistos.add(f.asiento)
            if f.asiento in libres:
                asignados[i] = f.asiento
            else:
                errores.append(f"Fila {f.numero_excel}: el asiento {f.asiento} no existe o ya está ocupado.")
        if len(filas) > len(libres):
            errores.append(f"Hay {len(filas)} pasajeros y solo {len(libres)} asientos libres.")
        else:
            pedidos = {f.asiento for f in filas if f.asiento}
            restantes = sorted((n for n in libres if n not in pedidos), key=int)
            sin_asiento = [i for i, f in enumerate(filas) if not f.asiento]
            asignados.update(zip(sin_asiento, restantes))

        # Los mensajes llevan el número de fila, nunca el DNI.
        vendidos = set(documentos.values())
        pasajeros: dict[int, Pasajero] = {}
        for i, f in enumerate(filas):
            if f.dni in vendidos:
                errores.append(f"Fila {f.numero_excel}: ese DNI ya tiene pasaje en este bus.")
            try:
                pasajeros[i] = self._pasajero(f)
            except SaltarFila as e:
                errores.append(f"Fila {f.numero_excel}: {e}")

        # Precio de cada asiento asignado: la tarifa del plano, el pactado o el PRECIO de la fila. Lo que no
        # sea la tarifa pasa por la misma regla de la pantalla de JELAF que la venta normal.
        precios: dict[int, tuple[Decimal, Decimal, int]] = {}
        rechazados: dict[str, list[str]] = {}
        bajo_tarifa = 0
        for i, numero in asignados.items():
            celda = libres[numero]
            precio_normal = a_decimal(celda.get("PrecioNormal")) or precio_de_celda(celda)
            precio = precio_normal
            if precio_pactado is not None or precio_excel:
                precio = precio_pactado if precio_pactado is not None else filas[i].precio
                problema = problema_de_precio(turno, celda, precio)
                if problema:
                    rechazados.setdefault(problema, []).append(numero)
                bajo_tarifa += precio < precio_normal
            precios[i] = (precio, precio_normal, int(celda.get("Nivel") or 1))
        etiqueta = "Precio del Excel" if precio_excel else f"Precio pactado S/ {precio_pactado}"
        for problema, plantilla in (
                ("clave", "{} menor a la tarifa en {} asientos ({}): este servicio pide la clave de descuento de JELAF."),
                ("sin_minimo", "{} menor a la tarifa en {} asientos ({}), y JELAF no trae precio mínimo para ellos."),
                ("minimo", "{} menor al mínimo de JELAF en {} asientos ({})."),
                ("maximo", "{} mayor al máximo de JELAF en {} asientos ({}).")):
            if problema in rechazados:
                numeros = rechazados[problema]
                errores.append(plantilla.format(etiqueta, len(numeros), _lista_asientos(numeros)))

        factura = None
        if ruc:
            # Razón social y dirección: lo escrito en la página manda; si falta, lo que JELAF tiene del RUC.
            # Pasan por el mismo _mayusculas que las del Excel (leer_fila): JELAF las guarda así.
            razon, dir_factura = _mayusculas(razon_social), _mayusculas(direccion)
            empresa = self._empresa(ruc) if not (razon and dir_factura) else {}
            razon = razon or _mayusculas(str(empresa.get("RazonSocial") or ""))
            dir_factura = dir_factura or _mayusculas(str(empresa.get("Direccion") or ""))
            if not razon:
                errores.append("JELAF no conoce el RUC: escribe la razón social.")
            factura = Facturacion(ruc=ruc, razon_social=razon, direccion=dir_factura)

        if errores:
            raise PlanInvalido(errores)

        asientos = [AsientoPlan(fila=f, pasajero=pasajeros[i], numero=asignados[i], precio=precios[i][0],
                                precio_normal=precios[i][1], nivel=precios[i][2]) for i, f in enumerate(filas)]
        por_operacion: dict[str, dict] = {}
        for a in asientos:
            resumen = por_operacion.setdefault(a.fila.operacion, {"operacion": a.fila.operacion, "asientos": 0,
                                                                  "monto": Decimal("0")})
            resumen["asientos"] += 1
            resumen["monto"] += a.precio
        avisos = []
        if not self._cerrado_web.get(_clave_viaje(filas[0]), False):
            # Si la web sigue vendiendo este bus, un cliente de WhatsApp puede ganar un asiento del plan.
            avisos.append("Este bus no tiene el plano cerrado a la venta web: sigue a la venta en WhatsApp.")
        if bajo_tarifa:
            avisos.append(f"{bajo_tarifa} asientos van por debajo de la tarifa (dentro del mínimo de JELAF).")
        return PlanBus(viaje=viaje, factura=factura,
                       asientos=asientos, total=sum((a.precio for a in asientos), Decimal("0")),
                       por_operacion=list(por_operacion.values()), avisos=avisos)

    def emitir_bus(self, plan: PlanBus) -> list[Resultado]:
        """
        Emite el plan de un bus completo: un comprobante por asiento (factura al RUC o boleta).

        Primero aparta TODOS los asientos o ninguno: si JELAF no deja apartar uno, se sueltan los ya
        apartados y no se emite nada (vender medio bus a una delegación es peor que no vender). Después
        emite de a uno, cada venta dentro del candado de emisión (_emitir), y en cada camino que corta
        (DetenerLote, error de programa, detener) suelta los bloqueos de los asientos que faltan. `detener`
        se mira antes de cada bloqueo y antes de cada venta: puesto antes del primer grabar-venta, se sueltan
        los apartados y no se emite nada. Con la programación cerrada en el turno releído no se aparta nada. El
        asiento en curso ya lo soltó o lo consumió _emitir: _emitir_con_candado si el candado se tomó, o
        _emitir mismo si no se pudo tomar (DetenerLote). Nunca se suelta dos veces el mismo bloqueo.
        """
        # Atributo, como en procesar: la página ve el avance y, si algo revienta, lo ya emitido.
        self.resultados = resultados = [Resultado() for _ in plan.asientos]
        self.bus_abortado = False
        if not plan.asientos:
            return resultados
        turno = self.jelaf.turno(plan.viaje)
        fecha = plan.asientos[0].fila.fecha    # validar_bus garantizó un solo viaje
        # El plan se armó antes de "EMITIR n": la programación pudo cerrarse mientras el operador revisaba.
        # Como en _vender, con el turno recién leído; cerrada, no se aparta nada (el lote termina en error).
        if str(turno.get("Xcierre") or "0").strip() == "1":
            detalle = "La programación está cerrada en JELAF: no se apartó ni se emitió nada."
            resultados[:] = [Resultado(estado="ERROR", detalle=detalle) for _ in plan.asientos]
            self.bus_abortado = True
            self.log(f"🛑 {detalle}")
            return resultados

        if self.simulacion:
            for i, a in enumerate(plan.asientos):
                try:
                    resultados[i] = self._simular(a.fila, turno, plan.viaje, a.numero, a.precio, a.precio_normal,
                                                  a.nivel, a.pasajero, plan.factura)
                except SaltarFila as e:
                    # Como en real (_emitir_con_candado → SALTADO): queda en ese asiento, no corta el lote.
                    resultados[i] = Resultado(estado="SALTADO", detalle=str(e))
                self._log_resultado(resultados[i])
            return resultados

        # 1) Apartar todo o nada.
        ids: list[int] = []
        prog = int(turno.get("CodiProgramacion") or 0)
        for a in plan.asientos:
            # Detener se mira antes de CADA bloqueo, también el primero: un Detener justo tras confirmar o
            # mientras se aparta suelta lo apartado y no emite nada (todavía no hubo ningún grabar-venta).
            if self.detener.is_set():
                self._detenido_antes_de_emitir(ids)
                return resultados
            # Todo dentro del try, también el manifiesto y el log: cualquier cosa que reviente aquí suelta
            # los ya apartados (regla 4), incluido el de este asiento si ya se agregó a `ids`.
            try:
                # Boletería consulta el manifiesto antes de cada bloquearAsiento (captura real), igual que _vender.
                self._apoyo("manifiesto", self.jelaf.consultar_manifiesto, turno.get("CodiSucursal"), prog)
                ids.append(self.jelaf.bloquear_asiento(cuerpo_bloqueo(turno, fecha, a.numero)))
                self.log(f"💺 Asiento {a.numero} apartado (S/ {a.precio}).")
            except ErrorJelaf as e:
                # Rechazo o sin respuesta: no se sigue con un bus a medias.
                self._soltar_varios(ids)
                detalle = (f"No se pudo apartar el asiento {a.numero} ({e}): se soltaron los {len(ids)} "
                           "ya apartados y no se emitió nada.")
                resultados[:] = [Resultado(estado="ERROR", detalle=detalle) for _ in plan.asientos]
                self.bus_abortado = True
                self.log(f"🛑 {detalle}")
                return resultados
            except Exception:
                # Error de programa: igual se sueltan los apartados antes de dejar subir el error.
                self._soltar_varios(ids)
                raise

        # 2) Emitir de a uno. Desde aquí, ids[i:] son los bloqueos que siguen en pie. Detener se mira antes
        # de cada asiento, también del primero: con i == 0 todavía no se emitió nada.
        for i, a in enumerate(plan.asientos):
            if self.detener.is_set():
                if i == 0:
                    self._detenido_antes_de_emitir(ids)
                else:
                    self._soltar_varios(ids[i:])
                    self.log("⏹ Detenido por el usuario. Se soltaron los asientos que faltaban; quedan como "
                             "NO PROCESADO.")
                break
            f = a.fila
            self.log(f"--- Fila {f.numero_excel}: {f.nombre} (DNI {ocultar_dni(f.dni)}) ---")
            try:
                resultados[i] = self._emitir(f, plan.viaje, a.numero, a.precio, a.precio_normal, a.nivel,
                                             a.pasajero, ids[i], plan.factura)
            except SaltarFila as e:
                resultados[i] = Resultado(estado="SALTADO", detalle=str(e))
            except ErrorJelafRechazo as e:
                resultados[i] = Resultado(estado="RECHAZADO", detalle=str(e))
            except ErrorJelaf as e:
                resultados[i] = Resultado(estado="ERROR", detalle=str(e))
            except DetenerLote as e:
                resultados[i] = e.resultado
                self.log(f"🛑 {e.resultado.detalle}")
                self._soltar_varios(ids[i + 1:])
                self.log("🛑 Lote DETENIDO: revisar en JELAF antes de volver a emitir este bus.")
                break
            except Exception as e:
                # Error de programa: no se sabe en qué paso quedó esta venta.
                resultados[i] = Resultado(estado="REVISAR", detalle=f"Error inesperado ({type(e).__name__}: {e}).")
                self.log(f"🛑 {resultados[i].detalle} Lote DETENIDO: revisar esta fila en JELAF.")
                self._soltar_varios(ids[i + 1:])
                break
            self._log_resultado(resultados[i])
        return resultados

    def _detenido_antes_de_emitir(self, ids: list[int]) -> None:
        """Bus: Detener antes del primer grabar-venta. Se sueltan los apartados; todo queda NO PROCESADO."""
        self._soltar_varios(ids)
        self.log(f"⏹ Detenido antes de emitir: se soltaron los {len(ids)} asientos apartados; no se emitió nada.")

    def _log_resultado(self, r: Resultado) -> None:
        icono = {"EMITIDO": "✅", "SIMULADO": "🧪", "SALTADO": "➖"}.get(r.estado, "❌")
        extra = f" asiento {r.asiento}" if r.asiento else ""
        extra += f" boleto {r.boleto}" if r.boleto else ""
        self.log(f"{icono} {r.estado}{extra}. {r.detalle}".strip())

    def _apoyo(self, que: str, funcion, *args) -> None:
        """Consultas que hace la pantalla alrededor de la venta: si fallan, la venta sigue."""
        try:
            funcion(*args)
        except (ErrorJelaf, KeyError, TypeError, ValueError) as e:
            self.log(f"(aviso) '{que}' falló, la venta sigue: {e}")

    # Venta --------------------------------------------------------------- #
    def _vender(self, f: Fila) -> Resultado:
        viaje = self._viaje(f)
        pasajero = self._pasajero(f)
        factura = self._facturacion(f)
        descartados: set[str] = set()
        precios_manuales: dict = {}
        for _ in range(INTENTOS_DE_ASIENTO):
            turno = self.jelaf.turno(viaje)
            if str(turno.get("Xcierre") or "0").strip() == "1":
                raise SaltarFila("La programación está cerrada en JELAF.")
            prog = int(turno.get("CodiProgramacion") or 0)
            _, documentos = ocupacion(turno)
            ya = next((a for a, d in documentos.items() if d == f.dni), None)
            if ya or f.dni in self._dnis.get(prog, set()):
                raise SaltarFila(f"Ese DNI ya tiene pasaje en este bus{f' (asiento {ya})' if ya else ''}.")
            numero, celda, precio = self._elegir_asiento(f, turno, descartados, precios_manuales)
            precio_normal = a_decimal(celda.get("PrecioNormal")) or precio
            nivel = int(celda.get("Nivel") or 1)
            if self.simulacion:
                return self._simular(f, turno, viaje, numero, precio, precio_normal, nivel, pasajero, factura)
            self._apoyo("manifiesto", self.jelaf.consultar_manifiesto, turno.get("CodiSucursal"), prog)
            try:
                ids = self.jelaf.bloquear_asiento(cuerpo_bloqueo(turno, f.fecha, numero))
            except ErrorJelafRechazo as e:
                self.log(f"Asiento {numero} no se pudo apartar ({e}); se prueba otro.")
                descartados.add(numero)
                continue
            self.log(f"💺 Asiento {numero} apartado (S/ {precio}).")
            return self._emitir(f, viaje, numero, precio, precio_normal, nivel, pasajero, ids, factura)
        raise SaltarFila(f"JELAF no dejó apartar {INTENTOS_DE_ASIENTO} asientos seguidos.")

    def _simular(self, f, turno, viaje, numero, precio, precio_normal, nivel, pasajero, factura) -> Resultado:
        """Arma todos los cuerpos (así se validan) sin enviar ninguna escritura."""
        cuerpo_bloqueo(turno, f.fecha, numero)
        cliente_para_jelaf(pasajero, self.hoy(), factura)
        cuerpo_venta(turno=turno, cajero=self.jelaf.cajero, empresa=self.jelaf.empresa,
                     correlativo=self.jelaf.correlativo, numero=numero, precio=precio,
                     precio_normal=precio_normal, nivel=nivel, p=pasajero, ultimos4=f.operacion,
                     fecha_viaje_jelaf=f.fecha, hoy=self.hoy(), factura=factura)
        prog = int(turno.get("CodiProgramacion") or 0)
        self._tomados.setdefault(prog, set()).add(numero)
        self._dnis.setdefault(prog, set()).add(f.dni)
        return Resultado(estado="SIMULADO", asiento=numero, precio=_dinero(precio),
                         comprobante="FACTURA" if factura else "BOLETA",
                         detalle=f"{viaje['HoraViaje']} · {nombre_para_jelaf(pasajero)} · nada enviado a JELAF.")

    def _emitir(self, f, viaje, numero, precio, precio_normal, nivel, pasajero, ids, factura) -> Resultado:
        """
        De a una con las ventas de WhatsApp (mismo candado de emisión). Si el candado no se puede tomar
        (el de api.py lanza TimeoutError al vencer la espera), todavía no se envió nada: se suelta el
        asiento aquí, porque _emitir_con_candado no llegó a correr, y se detiene el lote: si el candado
        no se toma, tampoco se va a tomar para la fila siguiente.
        """
        dentro = False
        try:
            with self.emision():
                dentro = True
                return self._emitir_con_candado(f, viaje, numero, precio, precio_normal, nivel, pasajero, ids,
                                                factura)
        except Exception as e:
            if dentro:
                raise          # con el candado tomado, _emitir_con_candado ya soltó o consumió el asiento
            self._soltar(ids)
            motivo = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            raise DetenerLote(Resultado(
                estado="ERROR", asiento=numero, precio=_dinero(precio),
                detalle=f"No se pudo tomar el candado de emisión ({motivo}): no se envió nada y se soltó el "
                        "asiento.")) from e

    def _emitir_con_candado(self, f, viaje, numero, precio, precio_normal, nivel, pasajero, ids,
                            factura) -> Resultado:
        """
        Con el asiento apartado: como boletería, todo seguido (DNI → promociones →
        grabar-pasajero → permiso, manifiesto → soltar bloqueo → grabar-venta).
        Cualquier fallo ANTES de grabar-venta suelta el asiento.
        """
        jelaf = self.jelaf
        try:
            pasajero_jelaf = self._pasajero(f)       # consultar-usuario justo antes, como la pantalla
            pasajero.id_cliente = pasajero_jelaf.id_cliente or pasajero.id_cliente
            self._apoyo("promociones", jelaf.consultar_promociones, {
                "Tipo": TIPO_DOC_DNI, "Numero": f.dni, "Fecha": f.fecha,
                "Origen": str(viaje["CodiOrigen"]), "Destino": str(viaje["CodiDestino"]),
                "Servicio": str(viaje["CodiServicio"]), "Empresa": str(viaje["CodiEmpresa"]),
                "Usuario": jelaf.cajero.get("CodiUsuario") or 0, "Nombre": nombre_para_jelaf(pasajero)})
            jelaf.grabar_pasajeros([cliente_para_jelaf(pasajero, self.hoy(), factura)])
            turno = jelaf.turno(viaje)
            # Otro (WhatsApp, boletería) pudo vender el asiento mientras lo teníamos apartado: se mira si ya
            # trae DOCUMENTO y no el conjunto de ocupados, porque no se sabe si JELAF marca FlagVenta en un
            # asiento solo bloqueado (el nuestro), y entonces se rechazarían todas las ventas. El except
            # de abajo suelta el bloqueo.
            if numero in ocupacion(turno)[1]:
                raise ErrorJelafRechazo(f"El asiento {numero} ya aparece vendido en JELAF.")
            venta = cuerpo_venta(turno=turno, cajero=jelaf.cajero, empresa=jelaf.empresa,
                                 correlativo=jelaf.correlativo, numero=numero, precio=precio,
                                 precio_normal=precio_normal, nivel=nivel, p=pasajero, ultimos4=f.operacion,
                                 fecha_viaje_jelaf=f.fecha, hoy=self.hoy(), factura=factura)
            self._apoyo("acceso", jelaf.acceso_usuario_modulo)
            self._apoyo("manifiesto", jelaf.consultar_manifiesto, turno.get("CodiSucursal"),
                        turno.get("CodiProgramacion") or 0)
            # Boletería suelta sus propios bloqueos justo antes de vender (captura real).
            jelaf.liberar_arreglo([ids])
        except Exception:
            self._soltar(ids)
            raise

        prog = int(turno.get("CodiProgramacion") or 0)
        try:
            valor = jelaf.grabar_venta(venta)
        except ErrorJelafRechazo as e:
            return Resultado(estado="RECHAZADO", asiento=numero, precio=_dinero(precio), detalle=str(e))
        except ErrorJelaf as e:
            raise DetenerLote(self._conciliar(viaje, numero, precio, f, e)) from e
        self._tomados.setdefault(prog, set()).add(numero)
        self._dnis.setdefault(prog, set()).add(f.dni)

        venta_hecha = next((v for v in valor.get("ListaVentasRealizadas") or [] if isinstance(v, dict)), {})
        boleto = str(venta_hecha.get("BoletoCompleto") or "")
        link = venta_hecha.get("LinkPag_FE") or ""
        avisos = []
        if not boleto:
            avisos.append("JELAF no devolvió el número de boleto: verificarlo en JELAF.")
        if venta_hecha and not str(venta_hecha.get("PasNombreCom") or "").strip():
            avisos.append("JELAF registró la venta SIN nombre del pasajero.")
        try:
            jelaf.convertir_venta_base64(cuerpo_comprobante(valor, jelaf.cajero))
        except ErrorJelaf as e:
            avisos.append(f"No se generó el imprimible ({e}); la venta está hecha.")
        self._apoyo("grabar-log", jelaf.grabar_log, f"VENTA MASIVA {boleto or '?'} ASIENTO(S) {numero}")
        return Resultado(estado="EMITIDO", asiento=numero, precio=_dinero(precio), boleto=boleto,
                         comprobante="FACTURA" if factura else "BOLETA",
                         link=link if isinstance(link, str) and link.startswith("http") else "",
                         detalle=" ".join(avisos))

    def _soltar(self, ids: int) -> None:
        try:
            self.jelaf.liberar_arreglo([ids])
            self.log("Asiento soltado en JELAF.")
        except ErrorJelaf as e:
            self.log(f"⚠️ No se pudo soltar el asiento (bloqueo {ids}): JELAF lo vence solo. {e}")

    def _soltar_varios(self, ids: list[int]) -> None:
        """Un solo liberarArregloAsientos para varios bloqueos; como _soltar, nunca lanza por JELAF."""
        if not ids:
            return        # nada apartado: no se manda una escritura vacía a JELAF
        try:
            self.jelaf.liberar_arreglo(list(ids))
            self.log(f"Se soltaron {len(ids)} asientos en JELAF.")
        except ErrorJelaf as e:
            self.log(f"⚠️ No se pudieron soltar {len(ids)} asientos (bloqueos {ids}): JELAF los vence solo. {e}")

    def _conciliar(self, viaje, numero, precio, f, error) -> Resultado:
        """grabar-venta sin respuesta clara: NO se reenvía. Se mira el plano para saber qué pasó."""
        try:
            _, documentos = ocupacion(self.jelaf.turno(viaje))
            en_plano = documentos.get(numero) == f.dni
            visto = ("el plano YA muestra al pasajero en el asiento: la venta probablemente se hizo"
                     if en_plano else "el plano todavía no muestra la venta")
        except ErrorJelaf:
            visto = "tampoco se pudo leer el plano"
        return Resultado(estado="REVISAR", asiento=numero, precio=_dinero(precio),
                         detalle=f"grabar-venta sin respuesta clara ({error}); {visto}. Buscar el boleto en JELAF.")


def preparar_filas(registros: list[dict]) -> list[Fila | Resultado]:
    """Una entrada por fila: Fila si se puede intentar, Resultado SALTADO si no."""
    filas: list[Fila | Resultado] = []
    for i, registro in enumerate(normalizar_filas(registros)):
        try:
            filas.append(leer_fila(i + 2, registro))
        except SaltarFila as e:
            filas.append(Resultado(estado="SALTADO", detalle=str(e)))
    return filas


def _cola_de_operacion(operacion: str) -> str:
    """Los 4 dígitos con que JELAF guarda la operación: igual que `cuerpo_venta` (relleno con ceros)."""
    return re.sub(r"\D", "", operacion)[-4:].rjust(4, "0")


def validar_bus(filas: list[Fila | Resultado], exigir_precio: bool = False) -> tuple[list[str], list[str]]:
    """Revisa el Excel completo del modo «bus completo» antes de tocar JELAF: (errores, avisos).

    Con algún error no se vende nada. Las filas descartadas ya son un error y no entran en las demás
    comprobaciones. Los DNI no se repiten en los mensajes (solo los números de fila)."""
    if not filas:
        return ["El Excel no tiene filas."], []
    errores: list[str] = []
    validas: list[Fila] = []
    for i, f in enumerate(filas):
        if isinstance(f, Resultado):
            errores.append(f"Fila {i + 2}: {f.detalle}")
        else:
            validas.append(f)
    if len({_clave_viaje(f) for f in validas}) > 1:
        errores.append("Todas las filas deben ser del mismo viaje (ORIGEN, DESTINO, FECHA, HORA).")
    errores += [f"Fila {f.numero_excel}: falta OPERACION." for f in validas if not f.operacion]
    if exigir_precio:      # «Precio del Excel»: cada pasajero trae el suyo
        errores += [f"Fila {f.numero_excel}: falta PRECIO." for f in validas if f.precio is None]
    primera_dni: dict[str, int] = {}
    for f in validas:
        if f.dni in primera_dni:
            errores.append(f"DNI repetido en las filas {primera_dni[f.dni]} y {f.numero_excel}.")
        else:
            primera_dni[f.dni] = f.numero_excel
    primera_asiento: dict[str, int] = {}
    for f in validas:
        if not f.asiento:
            continue
        if f.asiento in primera_asiento:
            errores.append(f"Asiento {f.asiento} repetido en las filas {primera_asiento[f.asiento]} y {f.numero_excel}.")
        else:
            primera_asiento[f.asiento] = f.numero_excel
    # Dos operaciones distintas que terminan igual: JELAF solo guarda los 4 últimos dígitos.
    avisos: list[str] = []
    primera_operacion: dict[str, str] = {}
    vistas: set[str] = set()
    for f in validas:
        if not f.operacion or f.operacion in vistas:
            continue
        vistas.add(f.operacion)
        cola = _cola_de_operacion(f.operacion)
        if cola in primera_operacion:
            avisos.append(f"Las operaciones {primera_operacion[cola]} y {f.operacion} terminan igual ({cola}): "
                          "en JELAF no se van a poder distinguir.")
        else:
            primera_operacion[cola] = f.operacion
    return errores, avisos
