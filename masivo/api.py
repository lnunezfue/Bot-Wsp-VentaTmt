"""
masivo/api.py — API de la emisión masiva desde Excel (/api/masivo/...).

La página es masivo_web/index.html (hosting: public_html/beta/masivo/). Lee el
Excel en el navegador, manda las filas, y aquí se venden de a una con
masivo/motor.py (la lógica de masivo_http.py), en un hilo aparte.

SEGURIDAD — esto emite comprobantes REALES en lote:
  - Cabecera X-Masivo-Token = MASIVO_TOKEN (otra clave que la de paneles).
    Sin MASIVO_TOKEN todo responde 503: falla cerrado, también en desarrollo.
  - Además el usuario y la clave de JELAF del operador, como en la ventana de
    escritorio. La clave vive en memoria solo mientras dura el lote: nunca en
    logs, disco ni respuestas.
  - No se aceptan las cuentas del bot: iniciar sesión con ellas cerraría su
    sesión y cortaría las ventas de WhatsApp.
  - Un lote a la vez. Límites por IP para la clave y para iniciar.
  - Emitir de verdad exige que el bot no esté en VENTA_MODO=simulacion y escribir
    "EMITIR <n>":
      · venta normal: en /iniciar (n = filas que se intentarán);
      · «bus completo» (modo "bus", una factura por asiento al RUC de la
        delegación): /iniciar solo LEE JELAF y arma el plan (asientos, precios,
        total). El lote queda en "esperando_confirmacion" y nada se escribe en
        JELAF hasta POST /confirmar con "EMITIR <n>" (n = asientos del plan).
        Sin confirmación en ESPERA_CONFIRMACION_SEGUNDOS, o con "detener",
        queda "cancelado" sin haber escrito nada. También en simulación espera.
  - La venta se hace dentro del candado de emisión del bot (regla 3).
  - Datos personales (Ley 29733): las filas (DNI, nombres) solo en memoria. En
    disco (masivo_lotes/) quedan los resultados SIN DNI ni nombres, para saber
    qué se emitió aunque el servicio se reinicie a mitad de un lote. Tampoco
    van a disco el RUC, la razón social ni la operación, ni el plan del bus
    (que sí lleva el RUC y la operación completos para la página).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import queue
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from limitador import Limitador, ip_cliente
from masivo import motor

log = logging.getLogger("masivo")

router = APIRouter(prefix="/api/masivo", tags=["masivo"])

MAX_FILAS = 500
ESPERA_PRECIO_SEGUNDOS = 600        # sin respuesta del operador, la fila se salta
ESPERA_CONFIRMACION_SEGUNDOS = 600  # bus completo: sin "EMITIR n" a tiempo, el lote se cancela
ESPERA_CANDADO_SEGUNDOS = 300       # el candado de emisión lo sueltan en segundos
MAX_LINEAS_LOG = 3000
MAX_LOTES_GUARDADOS = 30
CARPETA_LOTES = Path(__file__).resolve().parent.parent / "masivo_lotes"
# Activos = el hilo sigue vivo y no se puede iniciar otro lote. Los finales: terminado, revisar, detenido,
# error, interrumpido (reinicio a mitad) y, solo en bus, plan_invalido y cancelado (nada escrito en JELAF).
ESTADOS_ACTIVOS = {"iniciando", "preparando", "corriendo", "esperando_precio", "esperando_confirmacion"}
# Estados cuyo detalle puede traer el DNI o el nombre del Excel: no van a disco.
_DETALLE_CON_DATOS = {"SALTADO", "SIMULADO"}

_limite_fallos_clave = Limitador(maximo=10, ventana_segundos=900)
_limite_iniciar = Limitador(maximo=5, ventana_segundos=900)

# Lo pone api_ventas.py al arrancar (configurar). Fuera de eso: apagado.
_ajustes: dict = {"token": "", "cuentas_bot": set(), "lock_emision": lambda: None, "permitir_real": False}
# Se cambia en los tests por un JELAF falso.
crear_cliente = motor.ClienteJelaf

_lote_actual: "Lote | None" = None
_ultimo_guardado: dict | None = None
_lock_lotes = threading.Lock()


def configurar(*, token: str, cuentas_bot, lock_emision, permitir_real: bool) -> None:
    """
    `lock_emision`: función que devuelve el asyncio.Lock de emisión del bot (o
    None). `permitir_real`: False si el bot corre en VENTA_MODO=simulacion.
    """
    global _ultimo_guardado
    _ajustes.update(token=token or "", cuentas_bot={str(u).strip().upper() for u in cuentas_bot},
                    lock_emision=lock_emision, permitir_real=permitir_real)
    _ultimo_guardado = _cargar_ultimo()


# --------------------------------------------------------------------------- #
# Acceso
# --------------------------------------------------------------------------- #
def _verificar(token: str | None, request: Request) -> None:
    esperado = _ajustes["token"]
    if not esperado:
        raise HTTPException(status_code=503, detail="La emisión masiva no está configurada (MASIVO_TOKEN).")
    if not token or not hmac.compare_digest(token.encode(), esperado.encode()):
        if not _limite_fallos_clave.permitir(ip_cliente(request)):
            raise HTTPException(status_code=429, detail="Demasiados intentos. Espera unos minutos.")
        raise HTTPException(status_code=401, detail="Clave de acceso incorrecta.")


# --------------------------------------------------------------------------- #
# Lote
# --------------------------------------------------------------------------- #
class SinConfirmacionPendiente(Exception):
    """/confirmar llegó a un lote que no está esperando "EMITIR n"."""


class Lote:
    """Un Excel en proceso. Los métodos se llaman desde el hilo del lote y desde la API."""

    def __init__(self, filas: list, *, simulacion: bool, usuario: str, modo: str = "normal",
                 bus: dict | None = None):
        self.id = secrets.token_hex(8)
        self.creado = time.time()
        self.simulacion = simulacion
        self.usuario = usuario            # código del operador en JELAF (no es secreto)
        self.filas = filas                # list[Fila | Resultado]
        self.resultados = [f if isinstance(f, motor.Resultado) else motor.Resultado() for f in filas]
        self.estado = "iniciando"
        self.pregunta: dict | None = None
        self.detener = threading.Event()
        self.modo = modo                  # "normal" | "bus"
        # Bus completo: lo que escribió el operador en la página (ruc, razon_social, direccion,
        # precio_pactado, avisos de validar_bus). Solo en memoria: lleva el RUC.
        self.bus: dict = bus or {}
        # Vista del plan del bus para la página (RUC y operaciones completos): nunca va a disco.
        self.plan: dict | None = None
        self._confirmacion = threading.Event()   # la dispara confirmar() o pedir_detener()
        self._lineas: list[str] = []
        self._primera_linea = 0           # índice de la primera línea que sigue en memoria
        self._respuestas: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        # La carpeta se fija al crear el lote y no se relee en guardar(): si el hilo despierta después de que
        # alguien cambió CARPETA_LOTES (el teardown de un test), escribe donde empezó y no en la carpeta
        # real, cuya poda (_cargar_ultimo) podría borrar el registro de lotes de verdad.
        self._carpeta = CARPETA_LOTES

    # Registro ------------------------------------------------------------ #
    def log(self, mensaje: str) -> None:
        with self._lock:
            self._lineas.append(f"[{time.strftime('%H:%M:%S')}] {mensaje}")
            if len(self._lineas) > MAX_LINEAS_LOG:
                quitar = len(self._lineas) - MAX_LINEAS_LOG
                del self._lineas[:quitar]
                self._primera_linea += quitar
        self.guardar()

    def lineas_desde(self, desde: int) -> tuple[list[str], int]:
        with self._lock:
            inicio = max(0, desde - self._primera_linea)
            return list(self._lineas[inicio:]), self._primera_linea + len(self._lineas)

    # Precio distinto: el hilo espera la respuesta del operador ------------ #
    def preguntar_precio(self, fila, asiento: str, precio_jelaf: Decimal) -> Decimal | None:
        while not self._respuestas.empty():
            self._respuestas.get_nowait()
        pregunta_id = secrets.token_hex(4)
        self.pregunta = {
            "id": pregunta_id, "fila": fila.numero_excel, "nombre": fila.nombre, "asiento": asiento,
            "ruta": f"{fila.origen} → {fila.destino} {fila.fecha} {fila.hora}",
            "precio_excel": str(fila.precio) if fila.precio is not None else None,
            "precio_jelaf": str(precio_jelaf),
        }
        self.estado = "esperando_precio"
        self.log(f"❓ Fila {fila.numero_excel}: esperando el precio del operador…")
        try:
            limite = time.monotonic() + ESPERA_PRECIO_SEGUNDOS
            while True:
                restante = limite - time.monotonic()
                if restante <= 0:
                    self.log("⌛ Nadie respondió en 10 minutos: se salta la fila.")
                    return None
                try:
                    respuesta_id, precio = self._respuestas.get(timeout=restante)
                except queue.Empty:
                    continue
                if respuesta_id == pregunta_id:
                    return precio
        finally:
            self.pregunta = None
            if self.estado == "esperando_precio":
                self.estado = "corriendo"

    def responder(self, pregunta_id: str, precio: Decimal | None) -> bool:
        pregunta = self.pregunta
        if not pregunta or pregunta["id"] != pregunta_id:
            return False
        self._respuestas.put((pregunta_id, precio))
        return True

    def pedir_detener(self) -> bool:
        """
        True si el Detener llega antes de emitir (bus sin confirmar: se cancela sin escribir en JELAF). Se
        decide y se pone `detener` bajo `_lock`, el mismo de confirmar() y esperar_confirmacion(): o la
        confirmación ganó (estado "corriendo") o la gana el Detener; el mensaje del log no puede mentir.
        """
        with self._lock:
            antes_de_emitir = (self.estado in ("preparando", "esperando_confirmacion")
                               or (self.modo == "bus" and self.estado == "iniciando"))
            self.detener.set()
            pregunta = self.pregunta
            if pregunta:                       # que no quede esperando un precio
                self._respuestas.put((pregunta["id"], None))
            # Ni la confirmación del bus: con `detener` puesto, la espera termina en "cancelado".
            self._confirmacion.set()
        return antes_de_emitir

    # Bus completo: el hilo espera "EMITIR n" antes de escribir nada ------ #
    def esperar_confirmacion(self) -> bool:
        """
        True solo si el operador confirmó a tiempo y no pidió detener; si no, el lote queda "cancelado".
        El cambio de estado va dentro de `_lock`, igual que confirmar(): una confirmación que llega
        justo al vencer la espera o es la que vale, o recibe 409; nunca un "ok" de un lote cancelado.
        """
        # Tiempo leído al momento (y no como argumento por defecto): los tests lo achican.
        espera = ESPERA_CONFIRMACION_SEGUNDOS
        self.estado = "esperando_confirmacion"
        self.log(f"⏸ Plan listo, sin nada escrito en JELAF. Para emitir escribe {self.plan['confirmacion']} "
                 f"(la espera vence en {espera / 60:g} minutos).")
        self._confirmacion.wait(timeout=espera)
        with self._lock:
            confirmado = self._confirmacion.is_set() and not self.detener.is_set()
            self.estado = "corriendo" if confirmado else "cancelado"
        if confirmado:
            self.log("✅ Confirmado por el operador: se apartan los asientos y se emite.")
        elif self.detener.is_set():
            self.log("⏹ Cancelado por el operador: no se escribió nada en JELAF.")
        else:
            self.log("⌛ Nadie confirmó a tiempo: lote cancelado, no se escribió nada en JELAF.")
        return confirmado

    def confirmar(self, texto: str) -> None:
        """
        "EMITIR n" (n = asientos del plan; sin importar mayúsculas ni espacios de los bordes) despierta
        al hilo. ValueError si el texto no es ese; SinConfirmacionPendiente si el lote ya no la espera
        (otro modo, plan inválido, cancelado, detenido o ya confirmado: nunca se emite dos veces).
        """
        with self._lock:
            # `detener` también: un Detener ya pedido gana a la confirmación, aunque la espera no haya despertado.
            if (self.estado != "esperando_confirmacion" or self._confirmacion.is_set() or self.detener.is_set()
                    or not self.plan):
                raise SinConfirmacionPendiente()
            esperado = self.plan["confirmacion"]
            if (texto or "").strip().upper() != esperado:
                raise ValueError(f"Para emitir escribe: {esperado}")
            self._confirmacion.set()

    # Vista y disco ------------------------------------------------------- #
    def _resultados_actuales(self) -> list:
        proc = getattr(self, "procesador", None)
        return list(getattr(proc, "resultados", None) or self.resultados)

    def conteo(self) -> dict:
        conteo: dict[str, int] = {}
        for r in self._resultados_actuales():
            conteo[r.estado] = conteo.get(r.estado, 0) + 1
        return conteo

    def vista(self, desde: int) -> dict:
        lineas, siguiente = self.lineas_desde(desde)
        return {
            "id": self.id, "estado": self.estado, "simulacion": self.simulacion, "usuario": self.usuario,
            "modo": self.modo, "creado": self.creado, "total": len(self.filas), "conteo": self.conteo(),
            "lineas": lineas, "siguiente": siguiente, "pregunta": self.pregunta, "plan": self.plan,
            "resultados": [asdict(r) for r in self._resultados_actuales()],
        }

    def _detalle_para_disco(self, indice: int, r: motor.Resultado) -> str:
        """
        El detalle que se guarda. SALTADO y SIMULADO van vacíos (traen DNI o nombres). En los demás, el
        mensaje puede venir de JELAF (un rechazo, un error) y nombrar el RUC o la razón social de la factura:
        se tapan, la del Excel (en bus, la de la página) y la que JELAF devolvió, porque a disco no pasan.
        La operación no hace falta taparla: a JELAF solo van sus 4 últimos dígitos, no puede nombrarla.
        """
        if r.estado in _DETALLE_CON_DATOS:
            return ""
        detalle = r.detalle
        if not detalle:
            return detalle
        empresas = getattr(getattr(self, "procesador", None), "_empresas", None) or {}
        fila = self.filas[indice] if indice < len(self.filas) else None
        tapar: list[str] = []
        if isinstance(fila, motor.Fila) and fila.ruc:
            de_jelaf = str((empresas.get(fila.ruc) or {}).get("RazonSocial") or "")
            tapar += [fila.ruc, fila.razon_social, de_jelaf, " ".join(de_jelaf.split())]
        if self.modo == "bus" and self.bus.get("ruc"):
            # En bus el RUC y la razón social vienen de la página, no de la fila: también se tapan,
            # con la razón social que quedó en el plan (la escrita o la de JELAF).
            ruc = self.bus["ruc"]
            de_jelaf = str((empresas.get(ruc) or {}).get("RazonSocial") or "")
            del_plan = str((self.plan or {}).get("razon_social") or "")
            tapar += [ruc, self.bus.get("razon_social") or "", de_jelaf, " ".join(de_jelaf.split()), del_plan]
        for dato in tapar:
            if dato.strip():
                detalle = re.sub(re.escape(dato.strip()), "****", detalle, flags=re.IGNORECASE)
        return detalle

    def guardar(self) -> None:
        """
        Resultados sin DNI ni nombres, para no perder qué se emitió si el servicio se reinicia. Nunca el
        plan del bus (RUC, razón social y operaciones completos) ni los datos de la factura.
        """
        datos = {
            "id": self.id, "estado": self.estado, "simulacion": self.simulacion, "usuario": self.usuario,
            "modo": self.modo, "creado": self.creado, "total": len(self.filas), "conteo": self.conteo(),
            "resultados": [{**asdict(r), "detalle": self._detalle_para_disco(i, r)}
                           for i, r in enumerate(self._resultados_actuales())],
        }
        carpeta = self._carpeta
        try:
            carpeta.mkdir(exist_ok=True)
            temporal = carpeta / f"{self.id}.json.tmp"
            temporal.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
            temporal.replace(carpeta / f"lote_{int(self.creado)}_{self.id}.json")
        except OSError as e:
            log.warning("Masivo: no se pudo guardar el lote %s (%s).", self.id, type(e).__name__)


def _cargar_ultimo() -> dict | None:
    """El último lote guardado; si quedó a medias (reinicio), se marca 'interrumpido'."""
    try:
        archivos = sorted(CARPETA_LOTES.glob("lote_*.json"))
    except OSError:
        return None
    for viejo in archivos[:-MAX_LOTES_GUARDADOS]:
        try:
            viejo.unlink()
        except OSError:
            pass
    if not archivos:
        return None
    try:
        datos = json.loads(archivos[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if datos.get("estado") in ESTADOS_ACTIVOS:
        datos["estado"] = "interrumpido"
    # El plan no se guarda: tras un reinicio la página ve el lote sin él (y los lotes viejos, sin modo).
    datos.setdefault("modo", "normal")
    datos.update(lineas=[], siguiente=0, pregunta=None, plan=None)
    return datos


def _emision_compartida(loop: asyncio.AbstractEventLoop):
    """Contexto que toma el candado de emisión del bot (asyncio.Lock) desde el hilo del lote."""
    @contextmanager
    def emision():
        lock = _ajustes["lock_emision"]()
        if lock is None:
            yield
            return
        pedido = asyncio.run_coroutine_threadsafe(lock.acquire(), loop)
        try:
            pedido.result(timeout=ESPERA_CANDADO_SEGUNDOS)
        except BaseException:
            # Si el candado llegó a tomarse justo al vencer la espera, se suelta:
            # quedarse con él trabaría todas las ventas de WhatsApp.
            if not pedido.cancel() and pedido.done() and not pedido.cancelled() and pedido.exception() is None:
                loop.call_soon_threadsafe(lock.release)
            raise
        try:
            yield
        finally:
            loop.call_soon_threadsafe(lock.release)
    return emision


def _correr(lote: Lote, usuario: str, password: str, emision) -> None:
    jelaf = None
    try:
        lote.log("Conectando a JELAF (sin navegador)…")
        jelaf = crear_cliente(usuario, password)
        jelaf.iniciar()
        cajero = jelaf.cajero or {}
        lote.log(f"✅ Sesión iniciada: {cajero.get('Nombre') or usuario} · {cajero.get('NomSucursal') or ''} "
                 f"· terminal {cajero.get('Terminal')}")
        # Un procesador nuevo por lote (sin caché de otro lote). En bus, el mismo que arma el plan lo
        # emite: el viaje que guardó al preparar es el del plan.
        lote.procesador = motor.ProcesadorMasivo(
            jelaf, simulacion=lote.simulacion, log=lote.log, preguntar_precio=lote.preguntar_precio,
            detener=lote.detener, emision=emision)
        if lote.modo == "bus":
            plan = _preparar_bus(lote)
            # Sin plan válido, sin confirmación a tiempo o con "detener": se termina sin escribir en JELAF.
            if plan is None or not lote.esperar_confirmacion():
                return
            lote.procesador.emitir_bus(plan)
            if lote.procesador.bus_abortado:
                # Spec 4.4.1: JELAF no dejó apartar un asiento (se soltaron los apartados) o la programación
                # estaba cerrada (no se apartó nada). En los dos casos no se emitió nada; el motivo ya está en el log.
                lote.estado = "error"
                lote.log("❌ Bus no emitido: no se apartaron todos los asientos (ninguna factura emitida).")
                return
        else:
            for f in lote.filas:
                if isinstance(f, motor.Resultado):
                    lote.log(f"➖ Fila descartada del Excel: {f.detalle}")
            lote.estado = "corriendo"
            lote.procesador.procesar(lote.filas)
        conteo = lote.conteo()
        lote.estado = "revisar" if conteo.get("REVISAR") else ("detenido" if lote.detener.is_set() else "terminado")
        lote.log("🏁 Proceso terminado: " + " · ".join(f"{k}: {v}" for k, v in sorted(conteo.items())))
    except motor.ErrorJelaf as e:
        lote.estado = "error"
        lote.log(f"❌ {e}")
    except Exception as e:     # que un error inesperado no deje el lote colgado
        lote.estado = "error"
        lote.log(f"❌ Error inesperado: {type(e).__name__}.")
        log.exception("Masivo: error inesperado en el lote %s", lote.id)
    finally:
        # La sesión (y la clave) del operador no sobreviven al lote: el
        # procesador queda solo con sus resultados.
        if getattr(lote, "procesador", None):
            lote.procesador.jelaf = None
        jelaf = None
        lote.guardar()
        log.info("Masivo: lote %s terminó (%s, %s).", lote.id, lote.estado,
                 "simulación" if lote.simulacion else "REAL")


def _soles(valor: Decimal) -> str:
    return f"{Decimal(valor):.2f}"


def _vista_plan(lote: Lote, plan: motor.PlanBus | None, errores: list[str] | None = None) -> dict:
    """
    Lo que la página muestra antes de "EMITIR n". Lleva el RUC y la operación completos (la página es
    del operador), el DNI enmascarado y el nombre como el resumen de /revisar. Nunca va a disco.
    Sin plan (PlanInvalido): solo los errores y los avisos, sin asientos ni confirmación.
    """
    bus = lote.bus
    primera = lote.filas[0]
    hora = (plan.viaje.get("HoraViaje") if plan else "") or primera.hora
    vista = {
        "viaje": f"{primera.origen} → {primera.destino} · {primera.fecha} {hora}",
        "comprobante": "FACTURA" if bus["ruc"] else "BOLETA",
        "ruc": bus["ruc"],
        "razon_social": plan.factura.razon_social if plan and plan.factura else (bus["razon_social"] if bus["ruc"] else ""),
        "precio": _modo_precio(bus),
        "asientos": [], "total": "0.00", "por_operacion": [],
        # Primero los avisos del Excel (validar_bus) y después los de JELAF (preparar_bus).
        "avisos": list(bus["avisos"]) + (list(plan.avisos) if plan else []),
        "errores": list(errores or []), "confirmacion": "",
    }
    if plan:
        vista.update(
            asientos=[{"fila": a.fila.numero_excel, "asiento": a.numero, "dni": motor.ocultar_dni(a.fila.dni),
                       "nombre": a.fila.nombre, "precio": _soles(a.precio)} for a in plan.asientos],
            total=_soles(plan.total),
            por_operacion=[{"operacion": o["operacion"], "asientos": o["asientos"], "monto": _soles(o["monto"])}
                           for o in plan.por_operacion],
            confirmacion=f"EMITIR {len(plan.asientos)}",
        )
    return vista


def _modo_precio(bus: dict) -> str:
    if bus["precio_excel"]:
        return "excel"
    return "tarifa" if bus["precio_pactado"] is None else "pactado"


def _preparar_bus(lote: Lote) -> motor.PlanBus | None:
    """
    Arma el plan del bus SOLO leyendo JELAF. None si no se puede emitir (lote "plan_invalido", con todos
    los motivos en el plan y en el log). Un ErrorJelaf de lectura sube a _correr: lote "error".
    """
    lote.estado = "preparando"
    bus = lote.bus
    comprobante = f"factura a RUC {motor.ocultar_dni(bus['ruc'])}" if bus["ruc"] else "boleta"
    precio = {"excel": "precio del Excel", "tarifa": "tarifa del plano", "pactado": "precio pactado"}[_modo_precio(bus)]
    lote.log(f"📋 Bus completo: armando el plan solo con lecturas de JELAF ({comprobante}, {precio})…")
    try:
        plan = lote.procesador.preparar_bus(lote.filas, ruc=bus["ruc"], razon_social=bus["razon_social"],
                                            direccion=bus["direccion"], precio_pactado=bus["precio_pactado"],
                                            precio_excel=bus["precio_excel"])
    except motor.PlanInvalido as e:
        lote.plan = _vista_plan(lote, None, e.errores)
        lote.estado = "plan_invalido"
        lote.log("🛑 Este bus no se puede emitir (no se escribió nada en JELAF). Corrige y vuelve a empezar:")
        for error in e.errores:
            lote.log(f"   · {error}")
        return None
    lote.plan = _vista_plan(lote, plan)
    lote.log(f"📋 Plan: {len(plan.asientos)} asientos ({', '.join(a.numero for a in plan.asientos)}) · "
             f"total S/ {_soles(plan.total)}.")
    for aviso in lote.plan["avisos"]:
        lote.log(f"⚠ {aviso}")
    return plan


# --------------------------------------------------------------------------- #
# Peticiones
# --------------------------------------------------------------------------- #
_RE_USUARIO = re.compile(r"^[\w .\-]{1,40}$")


class _ConFilas(BaseModel):
    filas: list[dict[str, str]] = Field(min_length=1, max_length=MAX_FILAS)

    @field_validator("filas")
    @classmethod
    def _filas_acotadas(cls, filas):
        for fila in filas:
            if len(fila) > 40 or any(len(k) > 60 or len(v) > 200 for k, v in fila.items()):
                raise ValueError("Fila demasiado grande.")
        return filas


class PeticionRevisar(_ConFilas):
    modo: Literal["normal", "bus"] = "normal"
    precio_excel: bool = False


class PeticionIniciar(_ConFilas):
    usuario: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=100)
    simulacion: bool = True
    confirmacion: str = Field(default="", max_length=40)    # solo venta normal; el bus confirma en /confirmar
    modo: Literal["normal", "bus"] = "normal"
    # Solo «bus completo» (en venta normal se ignoran): el RUC (vacío = boleta) y el precio.
    ruc: str = Field("", max_length=11)
    razon_social: str = Field("", max_length=100)
    direccion: str = Field("", max_length=200)
    precio_pactado: str | None = Field(None, max_length=12)   # vacío = tarifa del plano
    precio_excel: bool = False                                # True = la columna PRECIO de cada fila

    @field_validator("usuario")
    @classmethod
    def _usuario_valido(cls, v):
        v = v.strip()
        if not _RE_USUARIO.fullmatch(v):
            raise ValueError("Usuario de JELAF inválido.")
        return v

    @field_validator("ruc")
    @classmethod
    def _ruc_solo_digitos(cls, v):
        # [0-9] y no \d: \d acepta dígitos de otros alfabetos. Que sea un RUC de SUNAT lo ve /iniciar.
        v = v.strip()
        if not re.fullmatch(r"[0-9]{0,11}", v):
            raise ValueError("El RUC son solo dígitos.")
        return v

    @field_validator("razon_social", "direccion")
    @classmethod
    def _sin_espacios_de_borde(cls, v):
        return v.strip()


class PeticionResponder(BaseModel):
    lote_id: str = Field(min_length=1, max_length=32)
    pregunta_id: str = Field(min_length=1, max_length=16)
    precio: str | None = Field(default=None, max_length=12)   # vacío = saltar la fila


class PeticionLote(BaseModel):
    lote_id: str = Field(min_length=1, max_length=32)


class PeticionConfirmar(BaseModel):
    lote_id: str = Field(min_length=1, max_length=32)
    confirmacion: str = Field(default="", max_length=40)


def _leer_precio(texto: str | None) -> Decimal | None:
    """
    Precio escrito por el operador ("S/ 65,50" → 65.50). None si viene vacío. Si no es un número finito
    mayor que 0 con dos decimales, 400: NaN e Infinity se descartan antes de comparar (NaN no se compara).
    """
    texto = (texto or "").replace("S/", "").replace(",", ".").strip()
    if not texto:
        return None
    try:
        precio = Decimal(texto)
        if not precio.is_finite():
            raise HTTPException(status_code=400, detail="Precio no válido.")
        # quantize también falla (InvalidOperation) con números enormes ("9e99").
        precio = precio.quantize(Decimal("0.01"))
    except InvalidOperation:
        raise HTTPException(status_code=400, detail="Precio no válido.") from None
    if precio <= 0:
        raise HTTPException(status_code=400, detail="Precio no válido.")
    return precio


# Spec 4.1: en «bus completo» la factura viene de la página; estas columnas del Excel no cuentan (ni
# para descartar una fila con un RUC mal escrito). PRECIO tampoco, salvo con «Precio del Excel».
_COLUMNAS_IGNORADAS_EN_BUS = {"RUC", "RAZON_SOCIAL", "DIRECCION"}


def _filas_del_excel(registros: list[dict], modo: str, precio_excel: bool = False) -> list:
    """preparar_filas, quitando antes en bus las columnas ignoradas: /revisar e /iniciar dicen lo mismo."""
    if modo == "bus":
        ignoradas = _COLUMNAS_IGNORADAS_EN_BUS | (set() if precio_excel else {"PRECIO"})
        registros = [{k: v for k, v in r.items() if motor.normalizar_cabecera(k) not in ignoradas}
                     for r in registros]
    return motor.preparar_filas(registros)


def _resumen(f) -> str:
    precio = f"S/ {f.precio}" if f.precio is not None else "sin precio"
    return (f"{f.origen} → {f.destino} · {f.fecha} {f.hora} · DNI {motor.ocultar_dni(f.dni)} · "
            f"{f.nombre} · {precio}")


@router.get("/estado")
def estado(request: Request, desde: int = 0, x_masivo_token: str | None = Header(None)):
    _verificar(x_masivo_token, request)
    lote = _lote_actual
    return {"permitir_real": _ajustes["permitir_real"],
            "lote": lote.vista(max(0, desde)) if lote else _ultimo_guardado}


@router.post("/revisar")
def revisar(req: PeticionRevisar, request: Request, x_masivo_token: str | None = Header(None)):
    """
    Valida el Excel sin tocar JELAF: qué filas se intentarán y por qué se descartan las demás. En «bus
    completo» además los errores (cualquiera impide arrancar) y los avisos de validar_bus.
    """
    _verificar(x_masivo_token, request)
    filas = _filas_del_excel(req.filas, req.modo, req.precio_excel)
    # Los campos sueltos (DNI siempre enmascarado) arman la ventana de resumen antes de emitir.
    vista = [{"fila": i + 2, "ok": True, "resumen": _resumen(f), "motivo": "", "origen": f.origen, "destino": f.destino,
              "fecha": f.fecha, "hora": f.hora, "dni": motor.ocultar_dni(f.dni), "nombre": f.nombre,
              "precio": None if f.precio is None else str(f.precio),
              # Con RUC la fila sale como factura. El RUC va enmascarado como el DNI: la página solo lo usa
              # para agrupar el resumen por empresa. En bus lo decide el RUC de la página, que aquí no llega.
              "comprobante": "" if req.modo == "bus" else "FACTURA" if f.ruc else "BOLETA",
              "ruc": motor.ocultar_dni(f.ruc) if f.ruc else ""}
             if isinstance(f, motor.Fila)
             else {"fila": i + 2, "ok": False, "resumen": "", "motivo": f.detalle} for i, f in enumerate(filas)]
    respuesta = {"filas": vista, "validas": sum(1 for v in vista if v["ok"])}
    if req.modo == "bus":
        errores, avisos = motor.validar_bus(filas, exigir_precio=req.precio_excel)
        respuesta.update(errores=errores, avisos=avisos)
    return respuesta


@router.post("/iniciar")
async def iniciar(req: PeticionIniciar, request: Request, x_masivo_token: str | None = Header(None)):
    global _lote_actual
    _verificar(x_masivo_token, request)
    _limite_iniciar.exigir(ip_cliente(request))
    if req.usuario.upper() in _ajustes["cuentas_bot"]:
        raise HTTPException(status_code=409, detail="Esa es una cuenta del bot de WhatsApp: entrar con ella "
                                                    "cortaría sus ventas. Usa tu propio usuario de JELAF.")
    filas = _filas_del_excel(req.filas, req.modo, req.precio_excel)
    bus = None
    if req.modo == "bus":
        # Siempre antes de preparar_bus, que cuenta con esto (un solo viaje, sin repetidos, con OPERACION).
        # Una fila mala y no arranca: nunca medio bus con filas descartadas.
        errores, avisos = motor.validar_bus(filas, exigir_precio=req.precio_excel)
        if errores:
            raise HTTPException(status_code=400, detail="El Excel no sirve para bus completo: "
                                                        + " · ".join(errores[:5]))
        if req.ruc and not motor.ruc_valido(req.ruc):   # sin RUC, boleta
            raise HTTPException(status_code=400, detail="RUC inválido.")
        if req.precio_excel and (req.precio_pactado or "").strip():
            raise HTTPException(status_code=400, detail="Elige precio del Excel o precio pactado, no los dos.")
        precio_pactado = _leer_precio(req.precio_pactado)
        if precio_pactado is None and (req.precio_pactado or "").strip():
            # Se escribió algo ("S/") que no deja ningún número: no se cae a la tarifa sin avisar.
            raise HTTPException(status_code=400, detail="Precio no válido.")
        bus = {"ruc": req.ruc, "razon_social": req.razon_social, "direccion": req.direccion,
               "precio_pactado": precio_pactado, "precio_excel": req.precio_excel, "avisos": avisos}
        validas = len(filas)
    else:
        validas = sum(1 for f in filas if isinstance(f, motor.Fila))
        if not validas:
            raise HTTPException(status_code=400, detail="Ninguna fila del Excel se puede vender. Revisa los motivos.")
    if not req.simulacion:
        if not _ajustes["permitir_real"]:
            raise HTTPException(status_code=409, detail="El servidor está en modo simulación: solo se puede simular.")
        # El bus no pide EMITIR aquí: se confirma en /confirmar, con el plan (asientos y total) a la vista.
        if req.modo == "normal" and req.confirmacion.strip().upper() != f"EMITIR {validas}":
            raise HTTPException(status_code=400, detail=f"Para emitir de verdad escribe: EMITIR {validas}")
    with _lock_lotes:
        if _lote_actual and _lote_actual.estado in ESTADOS_ACTIVOS:
            raise HTTPException(status_code=409, detail="Ya hay un lote en proceso. Espera a que termine o detenlo.")
        lote = Lote(filas, simulacion=req.simulacion, usuario=req.usuario, modo=req.modo, bus=bus)
        _lote_actual = lote
    log.info("Masivo: lote %s iniciado por %s (%s, %d filas, %d a intentar, %s).", lote.id, req.usuario,
             "bus completo" if req.modo == "bus" else "venta normal", len(filas), validas,
             "simulación" if req.simulacion else "REAL")
    emision = _emision_compartida(asyncio.get_running_loop())
    threading.Thread(target=_correr, args=(lote, req.usuario, req.password, emision),
                     name=f"masivo-{lote.id}", daemon=True).start()
    return {"lote_id": lote.id, "validas": validas}


def _lote(lote_id: str) -> Lote:
    lote = _lote_actual
    if not lote or not hmac.compare_digest(lote.id, lote_id):
        raise HTTPException(status_code=404, detail="Ese lote ya no está en proceso.")
    return lote


@router.post("/responder")
def responder(req: PeticionResponder, request: Request, x_masivo_token: str | None = Header(None)):
    """Precio que escribe el operador cuando el del Excel no es el de JELAF (vacío = saltar la fila)."""
    _verificar(x_masivo_token, request)
    lote = _lote(req.lote_id)
    precio = _leer_precio(req.precio)
    if not lote.responder(req.pregunta_id, precio):
        raise HTTPException(status_code=409, detail="Esa pregunta ya no está pendiente.")
    return {"status": "ok"}


@router.post("/confirmar")
def confirmar(req: PeticionConfirmar, request: Request, x_masivo_token: str | None = Header(None)):
    """Bus completo: "EMITIR n" con el plan a la vista. Recién después de esto se escribe en JELAF."""
    _verificar(x_masivo_token, request)
    lote = _lote(req.lote_id)
    try:
        lote.confirmar(req.confirmacion)
    except SinConfirmacionPendiente:
        raise HTTPException(status_code=409, detail="Ese lote no está esperando confirmación.") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    log.info("Masivo: lote %s confirmado (%s).", lote.id, "simulación" if lote.simulacion else "REAL")
    return {"status": "ok"}


@router.post("/detener")
def detener(req: PeticionLote, request: Request, x_masivo_token: str | None = Header(None)):
    """Se detiene al terminar la fila actual: nunca se corta una venta a la mitad."""
    _verificar(x_masivo_token, request)
    lote = _lote(req.lote_id)
    antes_de_emitir = lote.pedir_detener()      # decidido bajo el candado del lote, no leído aparte
    lote.log("⏹ Se cancelará sin escribir nada en JELAF…" if antes_de_emitir
             else "⏹ Se detendrá al terminar la fila actual…")
    return {"status": "ok"}
