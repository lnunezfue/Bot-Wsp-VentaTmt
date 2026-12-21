"""
Capa de LECTURA de los paneles. Solo SELECTs; nada de aqui escribe.

Cada funcion corresponde a un bloque visible de alguno de los tres paneles,
y devuelve estructuras ya listas para serializar a JSON. La idea es que
api_paneles.py sea una cascara delgada sobre este archivo.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta

import privacidad

from . import atencion, db, tiempo
from .registro import DIAS_DORMIDO, PASOS, VIAJES_FRECUENTE, VIAJES_OCASIONAL

DIAS_SEMANA = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]

# strftime('%w') en SQLite: 0 = domingo. Lo giramos a lunes = 0.
_SQL_DIA_SEMANA = "(CAST(strftime('%w', {col}) AS INTEGER) + 6) % 7"
_SQL_BLOQUE_2H = "CAST(strftime('%H', {col}) AS INTEGER) / 2"


def rango(desde: str | None = None, hasta: str | None = None, dias: int = 7) -> tuple[str, str]:
    """
    Normaliza el rango de fechas a dos ISO-8601 comparables como texto.
    Sin argumentos devuelve los ultimos `dias` dias, hasta el final de hoy.
    Lanza ValueError si una fecha no es YYYY-MM-DD o si desde > hasta (el
    router lo traduce a 400, N9).
    """
    fin = date.fromisoformat(hasta) if hasta else tiempo.hoy()
    ini = date.fromisoformat(desde) if desde else fin - timedelta(days=dias - 1)
    if ini > fin:
        raise ValueError("'desde' es posterior a 'hasta'.")
    if (fin - ini).days > 366:
        raise ValueError("El rango máximo es de un año.")
    return f"{ini.isoformat()}T00:00:00", f"{fin.isoformat()}T23:59:59"


# ===========================================================================
#  PANEL 1 - VENTAS
# ===========================================================================

# Tramos del recorrido para «cuánto tardan en cada paso» (de un evento al siguiente).
TRAMOS = [("enlace_abierto", "viaje_elegido", "Elegir el viaje"), ("viaje_elegido", "asiento_tocado", "Elegir asiento"),
          ("asiento_tocado", "pasajero_lleno", "Llenar los datos"), ("pasajero_lleno", "pago_iniciado", "Llegar al pago"),
          ("pago_iniciado", "pago_confirmado", "Pagar"), ("pago_confirmado", "boleto_emitido", "Emitir el boleto")]


def _mediana(valores: list[float]) -> float | None:
    if not valores:
        return None
    v = sorted(valores)
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def _percentil(valores: list[float], p: float) -> float | None:
    if not valores:
        return None
    v = sorted(valores)
    return v[min(len(v) - 1, int(round(p * (len(v) - 1))))]


def _segundos(a: str, b: str) -> float | None:
    try:
        s = (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except (TypeError, ValueError):
        return None
    return s if s >= 0 else None


def atencion_whatsapp(desde: str, hasta: str) -> dict:
    """
    Panel de Ventas, «Atención por WhatsApp» (29/10): cuántos escribieron, cuántas respuestas
    mandó el bot, cuántos abrieron la página y compraron, y cuánto tardan. Todo sale de lo que
    ya se guarda (evento, contacto, sesion_compra, venta): no hace falta tocar la base.
    """
    m = db.consultar_uno(
        """
        SELECT SUM(CASE WHEN paso = 'mensaje_recibido' THEN 1 ELSE 0 END) AS mensajes,
               SUM(CASE WHEN paso = 'enlace_enviado' THEN 1 ELSE 0 END) AS respuestas,
               COUNT(DISTINCT CASE WHEN paso = 'mensaje_recibido' THEN telefono END) AS personas
        FROM evento WHERE ocurrido_en BETWEEN ? AND ? AND paso IN ('mensaje_recibido', 'enlace_enviado')
        """, (desde, hasta))
    nuevas = db.consultar_uno("SELECT COUNT(*) FROM contacto WHERE primer_mensaje BETWEEN ? AND ?", (desde, hasta))[0]
    visitas = db.consultar_uno("SELECT COUNT(*) FROM sesion_compra WHERE abierta_en BETWEEN ? AND ?", (desde, hasta))[0]
    compras = db.consultar_uno(
        """
        SELECT COUNT(*) AS compras,
               COUNT(DISTINCT CASE WHEN telefono IN (SELECT telefono FROM evento WHERE paso = 'mensaje_recibido'
                                                     AND ocurrido_en BETWEEN ? AND ?) THEN telefono END) AS de_whatsapp
        FROM venta WHERE estado = 'emitida' AND comprado_en BETWEEN ? AND ?
        """, (desde, hasta, desde, hasta))
    hasta_comprar = [s for (a, b) in db.consultar(
        """
        SELECT s.abierta_en, v.comprado_en FROM venta v JOIN sesion_compra s ON s.booking_id = v.booking_id
        WHERE v.estado = 'emitida' AND v.comprado_en BETWEEN ? AND ?
        """, (desde, hasta)) if (s := _segundos(a, b)) is not None]
    # Tiempo en la aplicación y por paso: los eventos de las sesiones que se abrieron en el rango.
    pasos_de: dict[str, dict[str, str]] = {}
    extremos: dict[str, list[str]] = {}
    for booking, paso, cuando in db.consultar(
        """
        SELECT e.booking_id, e.paso, e.ocurrido_en FROM evento e JOIN sesion_compra s ON s.booking_id = e.booking_id
        WHERE s.abierta_en BETWEEN ? AND ? ORDER BY e.booking_id, e.ocurrido_en
        """, (desde, hasta)):
        pasos_de.setdefault(booking, {}).setdefault(paso, cuando)
        e = extremos.setdefault(booking, [cuando, cuando])
        e[1] = cuando
    en_app = [s for a, b in extremos.values() if a != b and (s := _segundos(a, b)) is not None]
    tramos = []
    for de, a, nombre in TRAMOS:
        valores = [s for p in pasos_de.values() if de in p and a in p and (s := _segundos(p[de], p[a])) is not None]
        tramos.append({"tramo": nombre, "mediana_seg": _mediana(valores), "sesiones": len(valores)})
    personas = m["personas"] or 0
    return {
        "mensajes": m["mensajes"] or 0, "respuestas": m["respuestas"] or 0, "personas": personas,
        "personas_nuevas": nuevas, "visitas": visitas, "compras": compras["compras"] or 0,
        "compraron_de_whatsapp": compras["de_whatsapp"] or 0,
        "conversion_personas": round((compras["de_whatsapp"] or 0) / personas * 100, 1) if personas else 0,
        "hasta_comprar_mediana_seg": _mediana(hasta_comprar), "hasta_comprar_p90_seg": _percentil(hasta_comprar, 0.9),
        "en_app_mediana_seg": _mediana(en_app), "tramos": tramos,
    }


def resumen_ventas(desde: str, hasta: str) -> dict:
    v = db.consultar_uno(
        """
        SELECT COUNT(*) AS ventas,
               COALESCE(SUM(cantidad_asientos), 0) AS boletos,
               COALESCE(SUM(monto_total), 0)       AS ingresos,
               COALESCE(SUM(monto_descuento), 0)   AS descuentos
        FROM venta
        WHERE estado = 'emitida' AND comprado_en BETWEEN ? AND ?
        """,
        (desde, hasta),
    )
    sesiones = db.consultar_uno(
        "SELECT COUNT(*) AS n FROM sesion_compra WHERE abierta_en BETWEEN ? AND ?",
        (desde, hasta),
    )
    boletos = v["boletos"] or 0
    ingresos = round(v["ingresos"] or 0, 2)
    intentos = sesiones["n"] or 0
    return {
        "ventas": v["ventas"] or 0,
        "boletos": boletos,
        "ingresos": ingresos,
        "descuentos": round(v["descuentos"] or 0, 2),
        "ticket_promedio": round(ingresos / boletos, 2) if boletos else 0,
        "sesiones": intentos,
        "conversion": round((v["ventas"] or 0) / intentos * 100, 1) if intentos else 0,
    }


def heatmap_horas(desde: str, hasta: str, base: str = "compra") -> dict:
    """
    Matriz dia de la semana x bloque de 2 horas.

    base='compra' -> cuando el cliente paga  (cuando hay que tener mostrador)
    base='salida' -> cuando sale el bus      (que turnos se llenan)

    Son dos preguntas distintas y el panel las muestra con el mismo dibujo.
    """
    col = "comprado_en" if base == "compra" else "sale_en"
    filas = db.consultar(
        f"""
        SELECT {_SQL_DIA_SEMANA.format(col=col)} AS dia,
               {_SQL_BLOQUE_2H.format(col=col)}  AS bloque,
               COALESCE(SUM(cantidad_asientos), 0) AS boletos
        FROM venta
        WHERE estado = 'emitida' AND {col} IS NOT NULL
          AND comprado_en BETWEEN ? AND ?
        GROUP BY dia, bloque
        """,
        (desde, hasta),
    )

    matriz = [[0] * 12 for _ in range(7)]
    for f in filas:
        if f["dia"] is None or f["bloque"] is None:
            continue
        matriz[int(f["dia"])][int(f["bloque"])] = f["boletos"]

    maximo = max((c for fila in matriz for c in fila), default=0)
    pico = None
    if maximo:
        for i, fila in enumerate(matriz):
            for j, v in enumerate(fila):
                if v == maximo:
                    pico = {"dia": DIAS_SEMANA[i], "desde": f"{j*2:02d}:00",
                            "hasta": f"{(j+1)*2:02d}:00", "boletos": v}
                    break
            if pico:
                break

    return {
        "base": base,
        "dias": DIAS_SEMANA,
        "bloques": [f"{h:02d}" for h in range(0, 24, 2)],
        "matriz": matriz,
        "maximo": maximo,
        "pico": pico,
    }


def ventas_por_dia(desde: str, hasta: str) -> list[dict]:
    filas = db.consultar(
        """
        SELECT date(comprado_en) AS dia,
               COALESCE(SUM(cantidad_asientos), 0) AS boletos,
               COALESCE(SUM(monto_total), 0)       AS ingresos
        FROM venta
        WHERE estado = 'emitida' AND comprado_en BETWEEN ? AND ?
        GROUP BY dia ORDER BY dia
        """,
        (desde, hasta),
    )
    return [
        {"dia": f["dia"], "boletos": f["boletos"], "ingresos": round(f["ingresos"], 2)}
        for f in filas
    ]


# Pasarela con la que se pagó cada venta (2026-10-21). Sale de pago.proveedor
# ('yupy' | 'niubiz'; NULL = yupy, ver esquema.sql). Una venta sin fila en pago
# (antigua o de prueba) se reconoce por su referencia ("NIUBIZ-<pedido>" es de
# Niubiz); si tampoco hay referencia, queda como 'sin_dato'. Solo lectura.
PASARELAS = ("yupy", "niubiz", "culqi")
_PASARELA_SQL = """CASE WHEN p.booking_id IS NOT NULL THEN COALESCE(p.proveedor, 'yupy')
                        WHEN v.referencia_pago LIKE 'NIUBIZ-%' THEN 'niubiz'
                        WHEN v.referencia_pago LIKE 'CULQI-%' THEN 'culqi'
                        WHEN v.referencia_pago IS NOT NULL THEN 'yupy'
                        ELSE 'sin_dato' END"""


def ventas_por_pasarela(desde: str, hasta: str) -> dict:
    """
    Cobros del rango por pasarela: total y por día. Cuenta lo que la pasarela
    cobró de verdad: ventas 'emitida' y 'cobrada_sin_emitir' (cobrada, aún sin
    boleto). No cuenta 'simulada' ni 'anulada'. Siempre trae yupy y niubiz,
    aunque una no tenga ventas; 'sin_dato' solo si hay alguna.
    """
    filas = db.consultar(
        f"""
        SELECT {_PASARELA_SQL} AS pasarela, date(v.comprado_en) AS dia,
               COUNT(*) AS ventas,
               COALESCE(SUM(v.cantidad_asientos), 0) AS boletos,
               COALESCE(SUM(v.monto_total), 0)       AS ingresos
        FROM venta v LEFT JOIN pago p ON p.booking_id = v.booking_id
        WHERE v.estado IN ('emitida', 'cobrada_sin_emitir') AND v.comprado_en BETWEEN ? AND ?
        GROUP BY pasarela, dia ORDER BY dia
        """,
        (desde, hasta),
    )
    total: dict[str, dict] = {k: {"pasarela": k, "ventas": 0, "boletos": 0, "ingresos": 0.0} for k in PASARELAS}
    por_dia: dict[str, dict] = {}
    for f in filas:
        t = total.setdefault(f["pasarela"], {"pasarela": f["pasarela"], "ventas": 0, "boletos": 0, "ingresos": 0.0})
        t["ventas"] += f["ventas"]
        t["boletos"] += f["boletos"]
        t["ingresos"] += f["ingresos"]
        d = por_dia.setdefault(f["dia"], {"dia": f["dia"], "ventas": {}, "ingresos": {}})
        d["ventas"][f["pasarela"]] = f["ventas"]
        d["ingresos"][f["pasarela"]] = round(f["ingresos"], 2)
    resumen = [t for t in total.values() if t["pasarela"] in PASARELAS or t["ventas"]]
    for t in resumen:
        t["ingresos"] = round(t["ingresos"], 2)
    return {"resumen": resumen, "por_dia": list(por_dia.values())}


def rutas_top(desde: str, hasta: str, limite: int = 8) -> list[dict]:
    filas = db.consultar(
        """
        SELECT origen, destino,
               COALESCE(SUM(cantidad_asientos), 0) AS boletos,
               COALESCE(SUM(monto_total), 0)       AS ingresos
        FROM venta
        WHERE estado = 'emitida' AND comprado_en BETWEEN ? AND ?
        GROUP BY origen, destino
        ORDER BY boletos DESC LIMIT ?
        """,
        (desde, hasta, limite),
    )
    return [
        {"ruta": f"{f['origen']} → {f['destino']}", "origen": f["origen"],
         "destino": f["destino"], "boletos": f["boletos"],
         "ingresos": round(f["ingresos"], 2)}
        for f in filas
    ]


def servicios_top(desde: str, hasta: str) -> list[dict]:
    filas = db.consultar(
        """
        SELECT COALESCE(servicio, 'Sin registrar') AS servicio,
               COALESCE(SUM(cantidad_asientos), 0) AS boletos,
               COALESCE(SUM(monto_total), 0)       AS ingresos
        FROM venta
        WHERE estado = 'emitida' AND comprado_en BETWEEN ? AND ?
        GROUP BY servicio ORDER BY boletos DESC
        """,
        (desde, hasta),
    )
    return db.filas_a_dict(filas)


def ultimas_ventas(limite: int = 20) -> list[dict]:
    filas = db.consultar(
        f"""
        SELECT v.id, v.comprado_en, v.nro_boleto, v.origen, v.destino, v.servicio,
               v.monto_total, v.estado, v.codigo_descuento,
               {_PASARELA_SQL} AS pasarela,
               (SELECT GROUP_CONCAT(b.asiento, ', ') FROM boleto b WHERE b.venta_id = v.id) AS asientos,
               (SELECT b.documento FROM boleto b WHERE b.venta_id = v.id LIMIT 1) AS documento
        FROM venta v LEFT JOIN pago p ON p.booking_id = v.booking_id
        ORDER BY v.comprado_en DESC LIMIT ?
        """,
        (limite,),
    )
    salida = []
    for f in filas:
        d = dict(f)
        doc = d.pop("documento", None)
        d["cliente"] = f"•••{doc[-5:]}" if doc else "—"
        d["ruta"] = f"{d['origen']} → {d['destino']}"
        salida.append(d)
    return salida


# ===========================================================================
#  PANEL 2 - INCIDENCIAS
# ===========================================================================

ETIQUETA_PASO = {
    "enlace_abierto": "Abrió el enlace de compra",
    "viaje_elegido": "Eligió un viaje",
    "asiento_tocado": "Tocó un asiento",
    "pasajero_lleno": "Llenó los datos del pasajero",
    "pago_iniciado": "Llegó al pago",
    "boleto_emitido": "Boleto emitido",
}


def embudo(desde: str, hasta: str) -> list[dict]:
    """
    Cuantas sesiones distintas alcanzaron cada paso. Como paso_maximo solo
    avanza, una sesion que llego a 'pago_iniciado' cuenta tambien en todos
    los pasos anteriores.
    """
    filas = db.consultar(
        """
        SELECT paso_maximo, COUNT(*) AS n
        FROM sesion_compra
        WHERE abierta_en BETWEEN ? AND ?
        GROUP BY paso_maximo
        """,
        (desde, hasta),
    )
    conteo = {f["paso_maximo"]: f["n"] for f in filas}

    pasos_visibles = list(ETIQUETA_PASO.keys())
    salida, anterior = [], None
    for paso in pasos_visibles:
        idx = PASOS.index(paso)
        # todas las sesiones cuyo paso_maximo esta en este paso o mas adelante
        alcanzaron = sum(n for p, n in conteo.items()
                         if p in PASOS and PASOS.index(p) >= idx)
        caida = None
        if anterior:
            caida = round((anterior - alcanzaron) / anterior * 100, 1) if anterior else 0
        salida.append({"paso": paso, "etiqueta": ETIQUETA_PASO[paso],
                       "sesiones": alcanzaron, "caida_pct": caida})
        anterior = alcanzaron
    return salida


def resumen_incidencias(desde: str, hasta: str) -> dict:
    inc = db.consultar_uno(
        """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN severidad = 'critica' THEN 1 ELSE 0 END) AS criticas,
               SUM(CASE WHEN severidad = 'grave'   THEN 1 ELSE 0 END) AS graves,
               SUM(CASE WHEN severidad = 'leve'    THEN 1 ELSE 0 END) AS leves,
               SUM(CASE WHEN resuelta = 0 THEN 1 ELSE 0 END) AS abiertas
        FROM incidencia WHERE ocurrido_en BETWEEN ? AND ? AND cierre_auto IS NULL
        """,
        (desde, hasta),
    )
    pagos = db.consultar_uno(
        """
        SELECT COUNT(*) AS intentos,
               SUM(CASE WHEN estado = 'emitida' THEN 1 ELSE 0 END) AS emitidas,
               SUM(CASE WHEN estado = 'cobrada_sin_emitir' THEN 1 ELSE 0 END) AS sin_emitir
        FROM venta WHERE comprado_en BETWEEN ? AND ?
        """,
        (desde, hasta),
    )
    intentos = pagos["intentos"] or 0
    emitidas = pagos["emitidas"] or 0
    return {
        "total": inc["total"] or 0,
        "criticas": inc["criticas"] or 0,
        "graves": inc["graves"] or 0,
        "leves": inc["leves"] or 0,
        "abiertas": inc["abiertas"] or 0,
        "intentos_pago": intentos,
        "emitidas": emitidas,
        "cobradas_sin_emitir": pagos["sin_emitir"] or 0,
        "tasa_exito": round(emitidas / intentos * 100, 1) if intentos else 0,
    }


def incidencias_por_tipo(desde: str, hasta: str) -> list[dict]:
    filas = db.consultar(
        """
        SELECT tipo, severidad, COUNT(*) AS n, MAX(ocurrido_en) AS ultima
        FROM incidencia WHERE ocurrido_en BETWEEN ? AND ? AND cierre_auto IS NULL
        GROUP BY tipo, severidad
        ORDER BY CASE severidad WHEN 'critica' THEN 0 WHEN 'grave' THEN 1 ELSE 2 END, n DESC
        """,
        (desde, hasta),
    )
    return db.filas_a_dict(filas)


# Abiertas con lo que la fila de la bandeja necesita: viaje y nombre del cliente (2026-10-22).
_SQL_ABIERTAS = """
    SELECT i.id, i.booking_id, COALESCE(i.telefono, s.telefono) AS telefono, i.tipo, i.severidad, i.mensaje,
           i.contexto, i.ocurrido_en, i.estado, i.repeticiones,
           s.origen, s.destino, s.fecha_viaje, s.hora_viaje,
           COALESCE((SELECT TRIM(COALESCE(cl.nombres, '') || ' ' || COALESCE(cl.paterno, '')) FROM cliente cl
                     WHERE cl.telefono = COALESCE(i.telefono, s.telefono) ORDER BY cl.ultima_compra DESC LIMIT 1),
                    ct.nombre_wa) AS cliente
    FROM incidencia i
    LEFT JOIN sesion_compra s ON s.booking_id = i.booking_id
    LEFT JOIN contacto ct ON ct.telefono = COALESCE(i.telefono, s.telefono)
    WHERE i.resuelta = 0 AND ({donde})
    ORDER BY CASE i.severidad WHEN 'critica' THEN 0 WHEN 'grave' THEN 1 ELSE 2 END, i.ocurrido_en DESC
    LIMIT ?
"""


def incidencias_abiertas(limite: int = 20) -> list[dict]:
    return db.filas_a_dict(db.consultar(_SQL_ABIERTAS.format(donde="1 = 1"), (limite,)))


# Leves que cuentan un intento de compra (para «intentó varias veces y no compró»).
_LEVES_DE_COMPRA = ("asiento_no_disponible", "pago_rechazado", "sesion_liberada", "pool_ocupado")
VENTANA_SENAL_HORAS = 24


def dinero_resuelto(booking_id: str) -> bool:
    """¿Una persona ya resolvió el dinero de esta compra (boleto a mano, devolución, otra compra, derivada)?"""
    acciones = tuple(sorted(atencion.RESUELVEN_DINERO))
    return db.consultar_uno(
        f"""
        SELECT 1 FROM atencion a JOIN incidencia i ON i.id = a.incidencia_id
        WHERE i.booking_id = ? AND i.severidad = 'critica' AND i.resuelta = 1
          AND a.accion IN ({",".join("?" * len(acciones))}) LIMIT 1
        """, (booking_id, *acciones)) is not None


def solucion_del_cliente(booking_id: str | None, telefono: str | None) -> dict | None:
    """
    Boleto a mano o devolución que el bot no ve como venta: de esta compra o, si no hay, un
    boleto a mano del mismo teléfono (misma_compra = False). Para la ficha.
    """
    fila = db.consultar_uno(
        """
        SELECT a.accion, a.nro_boleto, a.incidencia_id, a.creado_en,
               CASE WHEN i.booking_id = ? THEN 1 ELSE 0 END AS misma_compra
        FROM atencion a JOIN incidencia i ON i.id = a.incidencia_id
        LEFT JOIN sesion_compra s ON s.booking_id = i.booking_id
        WHERE i.severidad = 'critica' AND a.accion IN ('emitio_manual', 'devolucion', 'compro_otro')
          AND (i.booking_id = ? OR (a.accion = 'emitio_manual' AND COALESCE(i.telefono, s.telefono) = ?))
        ORDER BY misma_compra DESC, a.id DESC LIMIT 1
        """, (booking_id, booking_id, telefono))
    if fila is None:
        return None
    return {**dict(fila), "misma_compra": bool(fila["misma_compra"]), "etiqueta": atencion.ACCIONES[fila["accion"]][1]}


def compras_leves_con_cobro_niubiz(horas: int) -> list[str]:
    """Compras con una leve abierta y un cobro de Niubiz abierto de las últimas `horas`."""
    desde = (tiempo.ahora_dt() - timedelta(hours=horas)).isoformat(timespec="seconds")
    return [f[0] for f in db.consultar(
        """
        SELECT DISTINCT i.booking_id FROM incidencia i JOIN pago p ON p.booking_id = i.booking_id
        WHERE i.resuelta = 0 AND i.severidad = 'leve' AND p.proveedor = 'niubiz' AND p.estado = 'pendiente'
          AND p.creado_en >= ?
        """, (desde,))]


def veredictos_niubiz() -> dict[str, str]:
    """Lo último que dijo Niubiz de cada compra, consultado desde la ficha (evento niubiz_consultado)."""
    return {b: e for b, e in db.consultar(
        "SELECT booking_id, json_extract(detalle, '$.estado') FROM evento "
        "WHERE paso = 'niubiz_consultado' AND booking_id IS NOT NULL ORDER BY id") if e}


def senales_de_leves() -> dict[int, str]:
    """
    Leves abiertas que SÍ piden a una persona (suben a «Por atender» y no se archivan):
      - la compra abrió un cobro de Niubiz y no tiene boleto: pudo pagar con Yape (N63-SN),
        salvo que Niubiz ya haya dicho que no pagó (29/10: seguían marcadas y no se archivaban);
      - el mismo teléfono intentó 2 o más veces en 24 h y no compró: venta recuperable.
    """
    senales: dict[int, str] = {}
    veredictos = veredictos_niubiz()
    for f in db.consultar(
            """
            SELECT i.id, i.tipo, i.severidad, i.booking_id FROM incidencia i JOIN pago p ON p.booking_id = i.booking_id
            WHERE i.resuelta = 0 AND i.severidad = 'leve' AND COALESCE(p.proveedor, 'yupy') = 'niubiz'
              AND NOT EXISTS (SELECT 1 FROM venta v WHERE v.booking_id = i.booking_id AND v.estado = 'emitida')
            """):
        if atencion.cola_de(f["tipo"], f["severidad"]) != "leve":
            continue
        veredicto = veredictos.get(f["booking_id"])
        if veredicto in atencion.VEREDICTOS_NO_PAGO:
            continue
        senales[f["id"]] = ("Niubiz confirma que pagó y no tiene boleto: emitir a mano o devolver."
                            if veredicto in atencion.VEREDICTOS_PAGADO else
                            "Abrió un pago con Niubiz y no tiene boleto: pudo pagar con Yape. Consulta Niubiz.")
    desde = (tiempo.ahora_dt() - timedelta(hours=VENTANA_SENAL_HORAS)).isoformat(timespec="seconds")
    marcas = ",".join("?" * len(_LEVES_DE_COMPRA))
    filas = db.consultar(
        f"""
        SELECT i.id, COALESCE(i.telefono, s.telefono) AS tel, i.ocurrido_en, i.repeticiones
        FROM incidencia i LEFT JOIN sesion_compra s ON s.booking_id = i.booking_id
        WHERE i.resuelta = 0 AND i.severidad = 'leve' AND i.tipo IN ({marcas}) AND i.ocurrido_en >= ?
          AND COALESCE(i.telefono, s.telefono) IS NOT NULL
        """, (*_LEVES_DE_COMPRA, desde))
    por_tel: dict[str, list] = {}
    for f in filas:
        por_tel.setdefault(f["tel"], []).append(f)
    for tel, lista in por_tel.items():
        intentos = sum(f["repeticiones"] or 1 for f in lista)
        if intentos < 2:
            continue
        primera = min(f["ocurrido_en"] for f in lista)
        compro = db.consultar_uno("SELECT 1 FROM venta WHERE telefono = ? AND estado = 'emitida' AND comprado_en >= ? LIMIT 1",
                                  (tel, primera))
        if compro is None:     # el boleto emitido a mano no es una venta del bot, pero ya compró
            compro = db.consultar_uno(
                """
                SELECT 1 FROM atencion a JOIN incidencia i ON i.id = a.incidencia_id
                LEFT JOIN sesion_compra s ON s.booking_id = i.booking_id
                WHERE a.accion IN ('emitio_manual', 'compro_otro') AND COALESCE(i.telefono, s.telefono) = ?
                  AND a.creado_en >= ? LIMIT 1
                """, (tel, primera))
        if compro is None:
            for f in lista:
                senales.setdefault(f["id"], f"Intentó {intentos} veces y no compró: es una venta que se puede recuperar.")
    return senales


def bandeja(limite: int = 500) -> list[dict]:
    """
    Lo que va a «Por atender» y a «Fallas del sistema»: todas las que no son leves, más las
    leves con señal y las que alguien ya tomó (en seguimiento). Cada fila trae cola (atender | sistema), qué hacer y, si aplica, la señal.
    Las leves comunes no viajan aquí (resumen_leves): eran cientos y tapaban lo urgente.
    """
    senales = senales_de_leves()
    tipos = sorted(atencion.COLA_ATENDER | atencion.COLA_SISTEMA)
    ids = sorted(senales)
    donde = (f"i.severidad <> 'leve' OR i.estado = 'en_seguimiento' OR i.tipo IN ({','.join('?' * len(tipos))})"
             + (f" OR i.id IN ({','.join('?' * len(ids))})" if ids else ""))
    filas = db.filas_a_dict(db.consultar(_SQL_ABIERTAS.format(donde=donde), (*tipos, *ids, limite)))
    for f in filas:
        cola = atencion.cola_de(f["tipo"], f["severidad"])
        f["senal"] = senales.get(f["id"]) if cola == "leve" else None
        f["cola"] = "atender" if cola == "leve" else cola
        f["que_hacer"] = (atencion.QUE_HACER.get(f["tipo"]) or ("Escribirle al cliente" if f["senal"] else None)
                          or ("Seguir con el cliente" if f["estado"] == "en_seguimiento" else None))
    return filas


def _sql_compro(alias: str = "i") -> str:
    """1 si esa compra, o ese teléfono ese mismo día, terminó en boleto."""
    return f"""CASE WHEN EXISTS (
        SELECT 1 FROM venta v WHERE v.estado = 'emitida' AND (v.booking_id = {alias}.booking_id OR (
            v.telefono = COALESCE({alias}.telefono, (SELECT s2.telefono FROM sesion_compra s2 WHERE s2.booking_id = {alias}.booking_id))
            AND v.comprado_en >= {alias}.ocurrido_en AND v.comprado_en < date({alias}.ocurrido_en, '+1 day')))
    ) THEN 1 ELSE 0 END"""


def leves_de_hoy() -> int:
    """Cuántas leves comunes (sin dinero) van hoy: para la barra de estado de la bandeja."""
    excluidos = sorted(atencion.COLA_ATENDER | atencion.COLA_SISTEMA)
    return db.consultar_uno(
        f"SELECT COUNT(*) FROM incidencia WHERE severidad = 'leve' AND tipo NOT IN ({','.join('?' * len(excluidos))}) "
        "AND ocurrido_en >= ?", (*excluidos, f"{tiempo.hoy().isoformat()}T00:00:00"))[0]


def resumen_leves(dias: int = 14) -> dict:
    """
    Pestaña «Sin dinero»: hoy por tipo (y si es más de lo normal), las que vale la pena mirar
    (señales y ráfagas), los días anteriores y cuántas quedan sin archivar de días ya cerrados.
    «Normal» = promedio de los 7 días anteriores hasta esta misma hora.
    """
    ahora_dt = tiempo.ahora_dt()
    hoy = ahora_dt.date()
    hoy0 = f"{hoy.isoformat()}T00:00:00"
    hora = ahora_dt.strftime("%H:%M:%S")
    excluidos = sorted(atencion.COLA_ATENDER | atencion.COLA_SISTEMA)
    fuera = ",".join("?" * len(excluidos))
    por_tipo = db.filas_a_dict(db.consultar(
        f"""
        SELECT i.tipo, COUNT(*) AS n, SUM(i.repeticiones) AS veces, SUM({_sql_compro()}) AS compraron
        FROM incidencia i
        WHERE i.severidad = 'leve' AND i.tipo NOT IN ({fuera}) AND i.ocurrido_en >= ?
        GROUP BY i.tipo ORDER BY n DESC
        """, (*excluidos, hoy0)))
    hace7 = f"{(hoy - timedelta(days=7)).isoformat()}T00:00:00"
    normal = {f["tipo"]: f["n"] / 7 for f in db.consultar(
        f"""
        SELECT tipo, COUNT(*) AS n FROM incidencia
        WHERE severidad = 'leve' AND tipo NOT IN ({fuera}) AND ocurrido_en >= ? AND ocurrido_en < ?
          AND time(ocurrido_en) <= ?
        GROUP BY tipo
        """, (*excluidos, hace7, hoy0, hora))}
    rafagas = []
    for f in por_tipo:
        f["normal"] = round(normal.get(f["tipo"], 0), 1)
        f["rafaga"] = f["n"] >= 5 and f["n"] >= 3 * max(f["normal"], 1)
        if f["rafaga"]:
            rafagas.append({"tipo": f["tipo"], "n": f["n"], "normal": f["normal"]})
    desde_dias = f"{(hoy - timedelta(days=dias)).isoformat()}T00:00:00"
    por_dia = db.filas_a_dict(db.consultar(
        f"""
        SELECT substr(i.ocurrido_en, 1, 10) AS dia, COUNT(*) AS n, SUM({_sql_compro()}) AS compraron,
               SUM(CASE WHEN i.estado = 'archivada' THEN 1 ELSE 0 END) AS archivadas,
               SUM(CASE WHEN i.resuelta = 0 THEN 1 ELSE 0 END) AS abiertas
        FROM incidencia i
        WHERE i.severidad = 'leve' AND i.tipo NOT IN ({fuera}) AND i.ocurrido_en >= ? AND i.ocurrido_en < ?
        GROUP BY dia ORDER BY dia DESC
        """, (*excluidos, desde_dias, hoy0)))
    senales = senales_de_leves()
    ids = sorted(senales)
    mirar = []
    if ids:
        mirar = db.filas_a_dict(db.consultar(_SQL_ABIERTAS.format(donde=f"i.id IN ({','.join('?' * len(ids))})"),
                                             (*ids, len(ids))))
        for f in mirar:
            f["senal"] = senales[f["id"]]
    pendientes = db.consultar_uno(
        f"""
        SELECT COUNT(*) FROM incidencia
        WHERE resuelta = 0 AND estado = 'abierta' AND severidad = 'leve' AND tipo NOT IN ({fuera}) AND ocurrido_en < ?
        """, (*excluidos, hoy0))[0] - sum(1 for f in mirar if f["ocurrido_en"] < hoy0)
    return {"hoy": por_tipo, "rafagas": rafagas, "mirar": mirar, "dias": por_dia,
            "total_hoy": sum(f["n"] for f in por_tipo), "pendientes_archivar": max(0, pendientes)}


def resumen_abiertas() -> dict:
    """Total real de incidencias sin resolver (todas las fechas), por severidad: no depende del tope de la bandeja."""
    filas = db.consultar("SELECT severidad, COUNT(*) AS n FROM incidencia WHERE resuelta = 0 GROUP BY severidad")
    por_severidad = {"critica": 0, "grave": 0, "leve": 0}
    for f in filas:
        por_severidad[f["severidad"]] = f["n"]
    return {"total": sum(por_severidad.values()), "por_severidad": por_severidad}


def fallos_por_hora(horas: int = 24) -> list[dict]:
    desde = (tiempo.ahora_dt() - timedelta(hours=horas)).isoformat(timespec="seconds")
    filas = db.consultar(
        """
        SELECT strftime('%Y-%m-%dT%H', ocurrido_en) AS hora, COUNT(*) AS n
        FROM incidencia WHERE ocurrido_en >= ? AND cierre_auto IS NULL
        GROUP BY hora
        """,
        (desde,),
    )
    conteo = {f["hora"]: f["n"] for f in filas}
    ahora = tiempo.ahora_dt().replace(minute=0, second=0, microsecond=0)
    serie = []
    for i in range(horas - 1, -1, -1):
        h = ahora - timedelta(hours=i)
        clave = h.strftime("%Y-%m-%dT%H")
        serie.append({"hora": h.strftime("%H:00"), "fallos": conteo.get(clave, 0)})
    return serie


# ===========================================================================
#  PANEL 3 - FIDELIZACION
# ===========================================================================

def resumen_fidelizacion() -> dict:
    c = db.consultar_uno(
        """
        SELECT COUNT(*) AS clientes,
               SUM(CASE WHEN total_viajes >= 2 THEN 1 ELSE 0 END) AS recurrentes,
               SUM(CASE WHEN segmento = 'frecuente' THEN 1 ELSE 0 END) AS frecuentes,
               SUM(CASE WHEN segmento = 'dormido'   THEN 1 ELSE 0 END) AS dormidos,
               MAX(total_viajes) AS max_viajes
        FROM cliente WHERE total_viajes > 0
        """
    )
    cod = db.consultar_uno(
        """
        SELECT COUNT(*) AS enviados,
               SUM(CASE WHEN canjeado_en IS NOT NULL THEN 1 ELSE 0 END) AS canjeados
        FROM codigo_enviado WHERE estado_envio = 'enviado'
        """
    )
    clientes = c["clientes"] or 0
    enviados = cod["enviados"] or 0
    canjeados = cod["canjeados"] or 0
    return {
        "clientes": clientes,
        "recurrentes": c["recurrentes"] or 0,
        "tasa_recompra": round((c["recurrentes"] or 0) / clientes * 100, 1) if clientes else 0,
        "frecuentes": c["frecuentes"] or 0,
        "dormidos": c["dormidos"] or 0,
        "max_viajes": c["max_viajes"] or 0,
        "codigos_enviados": enviados,
        "codigos_canjeados": canjeados,
        "tasa_canje": round(canjeados / enviados * 100, 1) if enviados else 0,
        "umbrales": {"frecuente": VIAJES_FRECUENTE, "ocasional": VIAJES_OCASIONAL,
                     "dias_dormido": DIAS_DORMIDO},
    }


def top_clientes(limite: int = 20, segmento: str | None = None,
                 ordenar_por: str = "viajes") -> list[dict]:
    """
    ordenar_por='viajes'  → ranking por total de boletos (más frecuentes).
    ordenar_por='gasto'   → ranking por total gastado en soles (más valiosos).
    """
    orden = (
        "total_gastado DESC, total_viajes DESC"
        if ordenar_por == "gasto"
        else "total_viajes DESC, total_gastado DESC"
    )
    sql = """
        SELECT documento, nombres, paterno, materno, telefono,
               total_viajes, total_gastado, ultima_compra, segmento
        FROM cliente WHERE total_viajes > 0
    """
    params: list = []
    if segmento:
        sql += " AND segmento = ?"
        params.append(segmento)
    sql += f" ORDER BY {orden} LIMIT ?"
    params.append(limite)

    salida = []
    for f in db.consultar(sql, tuple(params)):
        d = dict(f)
        d["nombre"] = " ".join(x for x in [d.get("nombres"), d.get("paterno"), d.get("materno")] if x)
        d["documento_visible"] = f"•••{d['documento'][-5:]}" if d.get("documento") else "—"
        d["total_gastado"] = round(d["total_gastado"] or 0, 2)
        salida.append(d)
    return salida


def cadena_booking(booking_id: str) -> dict:
    """
    Devuelve la sesión, todos los eventos cronológicos y la venta (si existe)
    para un booking_id. Para la vista de cadena en el panel de incidencias.
    """
    sesion = db.consultar_uno(
        "SELECT * FROM sesion_compra WHERE booking_id = ?", (booking_id,)
    )
    eventos = db.consultar(
        """
        SELECT paso, ocurrido_en, detalle
        FROM evento WHERE booking_id = ?
        ORDER BY ocurrido_en
        """,
        (booking_id,),
    )
    venta = db.consultar_uno(
        "SELECT * FROM venta WHERE booking_id = ?", (booking_id,)
    )
    return {
        "sesion": dict(sesion) if sesion else None,
        "eventos": db.filas_a_dict(eventos),
        "venta": dict(venta) if venta else None,
    }


def distribucion_frecuencia() -> list[dict]:
    filas = db.consultar(
        """
        SELECT CASE WHEN total_viajes >= 5 THEN '5+' ELSE CAST(total_viajes AS TEXT) END AS viajes,
               COUNT(*) AS clientes
        FROM cliente WHERE total_viajes > 0
        GROUP BY viajes ORDER BY MIN(total_viajes)
        """
    )
    return db.filas_a_dict(filas)


def codigos(estado: str | None = None) -> list[dict]:
    sql = """
        SELECT c.codigo, c.descripcion, c.tipo, c.valor, c.segmento_objetivo,
               c.vence_en, c.estado, c.creado_en,
               (SELECT COUNT(*) FROM codigo_enviado e
                 WHERE e.codigo = c.codigo AND e.estado_envio = 'enviado') AS enviados,
               (SELECT COUNT(*) FROM codigo_enviado e
                 WHERE e.codigo = c.codigo AND e.canjeado_en IS NOT NULL) AS canjeados,
               (SELECT COALESCE(SUM(v.monto_total), 0) FROM codigo_enviado e
                 JOIN venta v ON v.id = e.venta_id WHERE e.codigo = c.codigo) AS ingreso_generado
        FROM codigo_descuento c
        WHERE c.documento_exclusivo IS NULL
    """
    params: tuple = ()
    if estado:
        sql += " AND c.estado = ?"
        params = (estado,)
    sql += " ORDER BY c.creado_en DESC"
    return db.filas_a_dict(db.consultar(sql, params))


# ===========================================================================
#  VENTA EN CURSO (las usa api_ventas.py para /confirmar y el PDF)
# ===========================================================================

def pago_de_booking(booking_id: str) -> dict | None:
    """El cobro registrado para esta venta (tabla pago: Yupy o Niubiz), o None."""
    return db.fila_a_dict(db.consultar_uno("SELECT * FROM pago WHERE booking_id = ?", (booking_id,)))


def booking_de_orden_yupy(payment_order_uid: str) -> str | None:
    """La venta cuyo cobro (actual o de un checkout anterior) es esta orden de Yupy."""
    fila = db.consultar_uno(
        """SELECT booking_id FROM pago
           WHERE yupy_transaction_id = ?
              OR EXISTS (SELECT 1 FROM json_each(COALESCE(transacciones_anteriores, '[]')) WHERE value = ?)""",
        (payment_order_uid, payment_order_uid),
    )
    return fila[0] if fila else None


def venta_de_booking(booking_id: str) -> dict | None:
    """La ultima venta registrada para este booking_id, con sus boletos, o None."""
    return _con_boletos(db.fila_a_dict(db.consultar_uno(
        "SELECT * FROM venta WHERE booking_id = ? ORDER BY id DESC LIMIT 1", (booking_id,)
    )))


def venta_por_id(venta_id: int) -> dict | None:
    """La venta con ese id (el del enlace firmado del PDF), con sus boletos, o None."""
    return _con_boletos(db.fila_a_dict(db.consultar_uno("SELECT * FROM venta WHERE id = ?", (venta_id,))))


def _con_boletos(venta: dict | None) -> dict | None:
    if venta is None:
        return None
    venta["boletos"] = db.filas_a_dict(db.consultar(
        "SELECT documento, nombres, paterno, materno, asiento, precio, nro_boleto, link_comprobante "
        "FROM boleto WHERE venta_id = ? ORDER BY id", (venta["id"],)
    ))
    return venta


# ===========================================================================
#  INCIDENCIAS - contacto, atenciones y casos atendidos
# ===========================================================================

def contacto_de(telefono: str | None) -> dict | None:
    """
    Lo que se sabe de quien escribio: perfil de WhatsApp, cuando escribio por
    ultima vez (de eso depende si se le puede mandar un mensaje normal: 24 h)
    y su historial como cliente. El documento va enmascarado.
    """
    if not telefono:
        return None
    c = db.fila_a_dict(db.consultar_uno(
        "SELECT nombre_wa, primer_mensaje, ultimo_mensaje, mensajes, enlaces_enviados "
        "FROM contacto WHERE telefono = ?", (telefono,)))
    cli = db.fila_a_dict(db.consultar_uno(
        """
        SELECT documento, nombres, paterno, materno, total_viajes, total_gastado,
               ultima_compra, segmento
        FROM cliente WHERE telefono = ? ORDER BY ultima_compra DESC LIMIT 1
        """, (telefono,)))
    ventana = None
    if c and c.get("ultimo_mensaje"):
        try:
            ventana = (datetime.fromisoformat(c["ultimo_mensaje"]) + timedelta(hours=24)).isoformat(timespec="seconds")
        except ValueError:
            ventana = None
    if cli:
        cli["nombre"] = " ".join(x for x in [cli.get("nombres"), cli.get("paterno"), cli.get("materno")] if x)
        cli["documento_visible"] = privacidad.documento(cli.pop("documento"))
        cli["total_gastado"] = round(cli["total_gastado"] or 0, 2)
    return {"telefono": telefono, "whatsapp": c, "ventana_hasta": ventana, "cliente": cli}


def pasajeros_de_venta(venta_id: int | None) -> list[dict]:
    if not venta_id:
        return []
    filas = db.consultar(
        "SELECT nombres, paterno, materno, documento, asiento, nro_boleto FROM boleto WHERE venta_id = ? ORDER BY asiento",
        (venta_id,))
    salida = []
    for f in filas:
        d = dict(f)
        d["nombre"] = " ".join(x for x in [d.pop("nombres"), d.pop("paterno"), d.pop("materno")] if x)
        d["documento"] = privacidad.documento(d["documento"])
        salida.append(d)
    return salida


def atenciones_de(incidencia_id: int) -> list[dict]:
    return db.filas_a_dict(db.consultar(
        """
        SELECT id, accion, resultado, canal_contacto, nota, nro_boleto, booking_nuevo, venta_id,
               referencia_devolucion, monto_devuelto_centimos, derivada_a, atendido_por, creado_en
        FROM atencion WHERE incidencia_id = ? ORDER BY creado_en, id
        """, (incidencia_id,)))


def casos_atendidos(desde: str, hasta: str, *, accion: str | None = None,
                    resultado: str | None = None, pagina: int = 1, por_pagina: int = 25,
                    origen: str | None = None, incidencias: list[int] | None = None) -> dict:
    """
    Registro de las acciones tomadas, paginado, con su incidencia. Por defecto solo las del
    equipo; origen="sistema" muestra las incidencias que el sistema cerro solo (la compra
    terminó en boleto) para poder revisarlas. `incidencias` (del buscador) limita la tabla a
    esas incidencias; una lista vacía no encuentra nada.
    """
    filtros, params = ["a.creado_en BETWEEN ? AND ?"], [desde, hasta]
    if incidencias is not None:
        ids = [int(i) for i in incidencias][:MAX_RESULTADOS_BUSQUEDA] or [-1]
        filtros.append(f"a.incidencia_id IN ({','.join('?' * len(ids))})")
        params += ids
    filtros.append("a.atendido_por = ?" if origen == "sistema" else "COALESCE(a.atendido_por, '') <> ?")
    params.append(atencion.SISTEMA)
    if accion:
        filtros.append("a.accion = ?")
        params.append(accion)
    if resultado:
        filtros.append("a.resultado = ?")
        params.append(resultado)
    donde = " AND ".join(filtros)
    total = db.consultar_uno(f"SELECT COUNT(*) AS n FROM atencion a WHERE {donde}", tuple(params))["n"]
    filas = db.consultar(
        f"""
        SELECT a.id, a.incidencia_id, a.accion, a.resultado, a.canal_contacto, a.nota,
               a.nro_boleto, a.booking_nuevo, a.venta_id, a.referencia_devolucion,
               a.monto_devuelto_centimos, a.derivada_a, a.atendido_por, a.creado_en,
               i.tipo, i.severidad, i.ocurrido_en, i.estado AS estado_incidencia, i.booking_id
        FROM atencion a JOIN incidencia i ON i.id = a.incidencia_id
        WHERE {donde}
        ORDER BY a.creado_en DESC, a.id DESC
        LIMIT ? OFFSET ?
        """, (*params, por_pagina, (pagina - 1) * por_pagina))
    por_accion = db.filas_a_dict(db.consultar(
        "SELECT accion, COUNT(*) AS n FROM atencion WHERE creado_en BETWEEN ? AND ? "
        "AND COALESCE(atendido_por, '') <> ? GROUP BY accion ORDER BY n DESC", (desde, hasta, atencion.SISTEMA)))
    cierre = db.consultar_uno(
        """
        SELECT COUNT(*) AS cerradas,
               AVG((julianday(resuelta_en) - julianday(ocurrido_en)) * 24) AS horas_promedio,
               SUM(CASE WHEN estado = 'derivada' THEN 1 ELSE 0 END) AS derivadas
        FROM incidencia
        WHERE estado IN ('resuelta', 'derivada') AND resuelta_en BETWEEN ? AND ? AND cierre_auto IS NULL
        """, (desde, hasta))
    solas = db.consultar_uno(
        "SELECT COUNT(*) AS n FROM incidencia WHERE cierre_auto = 'compra_terminada' AND resuelta_en BETWEEN ? AND ?",
        (desde, hasta))["n"]
    seguimiento = db.consultar_uno(
        "SELECT COUNT(*) AS n FROM incidencia WHERE estado = 'en_seguimiento'")["n"]
    # Los indicadores describen todo el rango; los filtros solo cambian la tabla.
    en_rango = db.consultar_uno(
        "SELECT COUNT(*) AS n, COALESCE(SUM(monto_devuelto_centimos), 0) AS c "
        "FROM atencion WHERE creado_en BETWEEN ? AND ? AND COALESCE(atendido_por, '') <> ?",
        (desde, hasta, atencion.SISTEMA))
    return {
        "total": total, "pagina": pagina, "por_pagina": por_pagina,
        "filas": db.filas_a_dict(filas),
        "por_accion": por_accion,
        "resumen": {
            "acciones": en_rango["n"],
            "cerradas": cierre["cerradas"] or 0,
            "derivadas": cierre["derivadas"] or 0,
            "cerradas_solas": solas,
            "horas_promedio": round(cierre["horas_promedio"], 1) if cierre["horas_promedio"] is not None else None,
            "en_seguimiento": seguimiento,
            "devuelto_centimos": en_rango["c"],
        },
    }


# ===========================================================================
#  INCIDENCIAS - abandonos y caidas
# ===========================================================================

def abandonos(desde: str, hasta: str) -> dict:
    """
    Donde se quedan las compras que no terminan, como evoluciona por dia y que
    errores aparecen en cada paso del flujo.
    """
    orden = {p: i for i, p in enumerate(PASOS)}
    donde = db.filas_a_dict(db.consultar(
        """
        SELECT paso_maximo AS paso, COUNT(*) AS sesiones,
               SUM(CASE WHEN estado IN ('fallida', 'rechazada') THEN 1 ELSE 0 END) AS con_error
        FROM sesion_compra
        WHERE abierta_en BETWEEN ? AND ? AND estado NOT IN ('emitida', 'en_curso')
        GROUP BY paso_maximo
        """, (desde, hasta)))
    donde.sort(key=lambda x: orden.get(x["paso"], 99))
    en_curso = db.consultar_uno(
        "SELECT COUNT(*) AS n FROM sesion_compra WHERE abierta_en BETWEEN ? AND ? AND estado = 'en_curso'",
        (desde, hasta))["n"]
    por_dia = db.filas_a_dict(db.consultar(
        """
        SELECT substr(abierta_en, 1, 10) AS dia, COUNT(*) AS sesiones,
               SUM(CASE WHEN estado = 'emitida' THEN 1 ELSE 0 END) AS emitidas,
               SUM(CASE WHEN estado = 'abandonada' THEN 1 ELSE 0 END) AS abandonadas,
               SUM(CASE WHEN estado IN ('fallida', 'rechazada') THEN 1 ELSE 0 END) AS con_error
        FROM sesion_compra WHERE abierta_en BETWEEN ? AND ?
        GROUP BY dia ORDER BY dia
        """, (desde, hasta)))
    errores = db.filas_a_dict(db.consultar(
        """
        SELECT COALESCE(s.paso_maximo, 'sin_compra') AS paso, i.tipo, i.severidad, COUNT(*) AS n
        FROM incidencia i LEFT JOIN sesion_compra s ON s.booking_id = i.booking_id
        WHERE i.ocurrido_en BETWEEN ? AND ? AND i.cierre_auto IS NULL
        GROUP BY paso, i.tipo, i.severidad
        """, (desde, hasta)))
    errores.sort(key=lambda x: (orden.get(x["paso"], 99), -x["n"]))
    return {"donde": donde, "en_curso": en_curso, "por_dia": por_dia, "errores_por_paso": errores}


# ===========================================================================
#  FIDELIZACION - top compradores y bonos
# ===========================================================================

def top_compradores(*, dias: int = 90, ordenar_por: str = "boletos", limite: int = 50) -> list[dict]:
    """
    Ranking por boletos o por gasto dentro del periodo (dias=0: todo el
    historico). A diferencia de top_clientes, mira solo las compras del
    periodo, no los totales de toda la vida.
    """
    orden = "gasto DESC, boletos DESC" if ordenar_por == "gasto" else "boletos DESC, gasto DESC"
    filtro, params = "", []
    if dias:
        filtro = "AND v.comprado_en >= ?"
        params.append(f"{(tiempo.hoy() - timedelta(days=dias - 1)).isoformat()}T00:00:00")
    filas = db.filas_a_dict(db.consultar(
        f"""
        SELECT b.documento, COUNT(*) AS boletos, COUNT(DISTINCT v.id) AS compras,
               COALESCE(SUM(b.precio), 0) AS gasto, MAX(v.comprado_en) AS ultima
        FROM boleto b JOIN venta v ON v.id = b.venta_id
        WHERE v.estado = 'emitida' AND b.documento IS NOT NULL {filtro}
        GROUP BY b.documento ORDER BY {orden} LIMIT ?
        """, (*params, limite)))
    if not filas:
        return []
    docs = [f["documento"] for f in filas]
    marcas = ",".join("?" * len(docs))
    clientes = {f["documento"]: dict(f) for f in db.consultar(
        f"SELECT documento, nombres, paterno, materno, telefono, segmento, total_viajes "
        f"FROM cliente WHERE documento IN ({marcas})", tuple(docs))}
    rutas = {f["documento"]: f["ruta"] for f in db.consultar(
        f"""
        SELECT documento, ruta FROM (
            SELECT b.documento, v.origen || ' → ' || v.destino AS ruta,
                   ROW_NUMBER() OVER (PARTITION BY b.documento
                                      ORDER BY COUNT(*) DESC, MAX(v.comprado_en) DESC) AS rn
            FROM boleto b JOIN venta v ON v.id = b.venta_id
            WHERE v.estado = 'emitida' AND b.documento IN ({marcas}) {filtro}
            GROUP BY b.documento, ruta
        ) WHERE rn = 1
        """, (*docs, *params))}
    hoy = tiempo.hoy().isoformat()
    con_bono = {f["documento_exclusivo"]: f["codigo"] for f in db.consultar(
        f"""
        SELECT c.documento_exclusivo, c.codigo FROM codigo_descuento c
        WHERE c.documento_exclusivo IN ({marcas}) AND c.estado = 'activo'
          AND (c.vence_en IS NULL OR c.vence_en >= ?)
          AND NOT EXISTS (SELECT 1 FROM codigo_enviado e WHERE e.codigo = c.codigo AND e.canjeado_en IS NOT NULL)
        """, (*docs, hoy))}
    salida = []
    for i, f in enumerate(filas, 1):
        c = clientes.get(f["documento"], {})
        salida.append({
            "puesto": i,
            # El documento completo solo sirve para "Crear bono"; en pantalla va enmascarado.
            "documento": f["documento"],
            "documento_visible": privacidad.documento(f["documento"]),
            "nombre": " ".join(x for x in [c.get("nombres"), c.get("paterno"), c.get("materno")] if x) or None,
            "telefono_visible": privacidad.telefono(c.get("telefono")) if c.get("telefono") else None,
            "segmento": c.get("segmento"),
            "boletos": f["boletos"], "compras": f["compras"],
            "gasto": round(f["gasto"], 2),
            "promedio": round(f["gasto"] / f["boletos"], 2) if f["boletos"] else 0,
            "ultima": f["ultima"], "ruta_favorita": rutas.get(f["documento"]),
            "viajes_totales": c.get("total_viajes"),
            "bono_activo": con_bono.get(f["documento"]),
        })
    return salida


def destinatarios_lote(grupo: dict) -> list[dict]:
    """Clientes a los que se les crearia un lote de bonos ({documento, telefono})."""
    if grupo["tipo"] == "top":
        top = top_compradores(dias=grupo.get("dias", 90), ordenar_por=grupo.get("orden", "boletos"),
                              limite=grupo.get("n", 50))
        docs = [t["documento"] for t in top]
    elif grupo["tipo"] == "segmento":
        docs = [f["documento"] for f in db.consultar(
            "SELECT documento FROM cliente WHERE segmento = ? AND total_viajes > 0 "
            "ORDER BY total_viajes DESC LIMIT 2000", (grupo["segmento"],))]
    else:
        docs = list(dict.fromkeys(grupo.get("documentos") or []))
    if not docs:
        return []
    filas = db.consultar(
        f"SELECT documento, telefono FROM cliente WHERE documento IN ({','.join('?' * len(docs))})",
        tuple(docs))
    return db.filas_a_dict(filas)


_ESTADO_BONO_SQL = """
    CASE
        WHEN EXISTS (SELECT 1 FROM codigo_enviado e WHERE e.codigo = c.codigo AND e.canjeado_en IS NOT NULL) THEN 'canjeado'
        WHEN c.estado = 'anulado' THEN 'anulado'
        WHEN c.vence_en IS NOT NULL AND c.vence_en < :hoy THEN 'vencido'
        ELSE 'vigente'
    END
"""


def bonos_panel(*, estado: str | None = None, origen: str | None = None,
                pagina: int = 1, por_pagina: int = 25) -> dict:
    """Bonos personales con su estado calculado, reglas y ultimos lotes."""
    hoy = tiempo.hoy().isoformat()
    base = f"""
        SELECT c.codigo, c.descripcion, c.tipo, c.valor, c.tope_descuento, c.vence_en, c.creado_en,
               c.documento_exclusivo, c.regla_id, c.lote_id,
               {_ESTADO_BONO_SQL} AS estado_bono,
               (SELECT e.estado_envio FROM codigo_enviado e WHERE e.codigo = c.codigo LIMIT 1) AS envio,
               cl.nombres, cl.paterno
        FROM codigo_descuento c LEFT JOIN cliente cl ON cl.documento = c.documento_exclusivo
        WHERE c.documento_exclusivo IS NOT NULL
    """
    params: dict = {"hoy": hoy}
    if origen == "regla":
        base += " AND c.regla_id IS NOT NULL"
    elif origen == "lote":
        base += " AND c.lote_id IS NOT NULL"
    consulta = f"SELECT * FROM ({base})"
    if estado:
        consulta += " WHERE estado_bono = :estado"
        params["estado"] = estado
    total = db.consultar_uno(f"SELECT COUNT(*) AS n FROM ({consulta})", params)["n"]
    filas = db.filas_a_dict(db.consultar(
        consulta + " ORDER BY creado_en DESC LIMIT :lim OFFSET :off",
        {**params, "lim": por_pagina, "off": (pagina - 1) * por_pagina}))
    for f in filas:
        f["documento_visible"] = privacidad.documento(f.pop("documento_exclusivo"))
        f["nombre"] = " ".join(x for x in [f.pop("nombres"), f.pop("paterno")] if x) or None
    conteo = {f["estado_bono"]: f["n"] for f in db.consultar(
        f"SELECT {_ESTADO_BONO_SQL} AS estado_bono, COUNT(*) AS n FROM codigo_descuento c "
        "WHERE c.documento_exclusivo IS NOT NULL GROUP BY estado_bono", {"hoy": hoy})}
    por_vencer = db.consultar_uno(
        f"SELECT COUNT(*) AS n FROM codigo_descuento c WHERE c.documento_exclusivo IS NOT NULL "
        f"AND ({_ESTADO_BONO_SQL}) = 'vigente' AND c.vence_en IS NOT NULL AND c.vence_en <= :limite",
        {"hoy": hoy, "limite": (tiempo.hoy() + timedelta(days=7)).isoformat()})["n"]
    reglas = db.filas_a_dict(db.consultar(
        """
        SELECT r.*, (SELECT COUNT(*) FROM codigo_descuento c WHERE c.regla_id = r.id) AS bonos_creados,
               (SELECT COUNT(*) FROM codigo_descuento c JOIN codigo_enviado e ON e.codigo = c.codigo
                 WHERE c.regla_id = r.id AND e.canjeado_en IS NOT NULL) AS bonos_canjeados
        FROM regla_bono r ORDER BY r.activa DESC, r.id DESC
        """))
    lotes = db.filas_a_dict(db.consultar(
        "SELECT id, nombre, filtro, cantidad, creado_en FROM lote_bono ORDER BY id DESC LIMIT 10"))
    return {
        "resumen": {"vigentes": conteo.get("vigente", 0), "canjeados": conteo.get("canjeado", 0),
                    "vencidos": conteo.get("vencido", 0), "anulados": conteo.get("anulado", 0),
                    "por_vencer_7_dias": por_vencer},
        "total": total, "pagina": pagina, "por_pagina": por_pagina,
        "bonos": filas, "reglas": reglas, "lotes": lotes,
    }


# --- Administración: ciudades y pasarelas fuera de la venta ------------------ #
# Sin @seguro a propósito: api_ventas decide qué hacer si la base falla (vende
# como si no hubiera nada cerrado, regla 5) y el panel muestra el error.
def ciudades_cerradas() -> dict[str, dict]:
    """Ciudades que el panel sacó de la venta: {codigo: {motivo, cerrada_en}}."""
    return {f["codigo"]: {"motivo": f["motivo"], "cerrada_en": f["cerrada_en"]}
            for f in db.consultar("SELECT codigo, motivo, cerrada_en FROM ciudad_cerrada")}


def pasarelas_apagadas() -> dict[str, dict]:
    """Medios de pago apagados desde el panel: {medio: {motivo, apagada_en}}."""
    return {f["medio"]: {"motivo": f["motivo"], "apagada_en": f["apagada_en"]}
            for f in db.consultar("SELECT medio, motivo, apagada_en FROM pasarela_apagada")}


def compra_whatsapp_panel() -> dict | None:
    """
    El botón de compra de WhatsApp según el panel: {activa, motivo, cambiado_en},
    o None si el panel nunca lo tocó (entonces vale el .env). Sin @seguro: api_ventas
    decide qué hacer si la base falla.
    """
    f = db.consultar_uno("SELECT valor, motivo, cambiado_en FROM ajuste_panel WHERE clave = 'compra_whatsapp'")
    return None if f is None else {"activa": f["valor"] == "1", "motivo": f["motivo"], "cambiado_en": f["cambiado_en"]}


# ===========================================================================
#  INCIDENCIAS - pago de la compra y buscador (22/10/2026)
# ===========================================================================

def pedidos_de_pago(pago: dict | None) -> list[str]:
    """Todos los pedidos de Niubiz de una compra: el vigente y los de cobros anteriores."""
    if not pago:
        return []
    refs = [pago.get("yupy_transaction_id")]
    try:
        refs += json.loads(pago.get("transacciones_anteriores") or "[]")
    except (TypeError, ValueError):
        pass
    pedidos = [str(r)[len("NIUBIZ-"):] for r in refs if str(r or "").startswith("NIUBIZ-")]
    if pago.get("proveedor") == "niubiz" and pago.get("pedido"):
        pedidos.insert(0, str(pago["pedido"]))
    return list(dict.fromkeys(pedidos))


def dias_del_pago(pago: dict) -> list[str]:
    """Días en que pudo pagar: el del cobro y el de su último cambio (y el siguiente si fue cerca de medianoche)."""
    dias = set()
    for marca in (pago.get("creado_en"), pago.get("actualizado_en")):
        if not marca or len(marca) < 10:
            continue
        dias.add(marca[:10])
        if marca[11:16] >= "23:30":
            dias.add((date.fromisoformat(marca[:10]) + timedelta(days=1)).isoformat())
    return sorted(dias)[:3]


def critica_abierta(booking_id: str) -> int | None:
    """La incidencia crítica abierta de esta compra (reclamo, cobro sin boleto…), si hay una."""
    fila = db.consultar_uno("SELECT id FROM incidencia WHERE booking_id = ? AND resuelta = 0 AND severidad = 'critica' "
                            "ORDER BY id LIMIT 1", (booking_id,))
    return fila[0] if fila else None


def pago_para_panel(booking_id: str | None) -> dict | None:
    """El cobro de la compra para la ficha, sin tokens de Yupy ni nada de la tarjeta salvo lo resumido."""
    pago = pago_de_booking(booking_id) if booking_id else None
    if not pago:
        return None
    try:
        autorizacion = json.loads(pago.get("autorizacion") or "null")
    except (TypeError, ValueError):
        autorizacion = None
    return {
        "proveedor": pago.get("proveedor") or "yupy",
        "referencia": pago.get("yupy_transaction_id"),
        "pedido": pago.get("pedido"),
        "pedidos": pedidos_de_pago(pago),
        "monto": pago["monto_centimos"] / 100,
        "estado": pago.get("estado"),
        "creado_en": pago.get("creado_en"),
        "autorizacion": autorizacion if isinstance(autorizacion, dict) else None,
    }


MAX_RESULTADOS_BUSQUEDA = 200
_RE_ID = re.compile(r"^#?\d{1,7}$")
# Un pedido de Niubiz siempre tiene 12 dígitos (api_ventas: 10**11 + …): 8 dígitos son un DNI.
_RE_PEDIDO = re.compile(r"^(?:NIUBIZ-)?(\d{12})$", re.IGNORECASE)
_RE_DNI = re.compile(r"^\d{8}$")
_RE_BOOKING = re.compile(r"^[0-9a-f-]{6,64}$", re.IGNORECASE)
# Correlativo del comprobante como lo da JELAF (BoletoCompleto): serie de boleta o factura y
# número, a veces con ceros a la izquierda (B001-0045877). Va antes que el booking: "b001-45877"
# también parece un trozo de booking.
_RE_BOLETO = re.compile(r"^([BF]\d{3})\s*-\s*(\d{1,10})$", re.IGNORECASE)


def interpretar_busqueda(q: str) -> tuple[str, str | int]:
    """
    '#274' o '274' → ('id', 274); '275798687692' o 'NIUBIZ-…' → ('pedido', …);
    '72677853' → ('dni', …); '958 477 812' o '+51958477812' → ('telefono', '51958477812');
    'B001-45877' → ('boleto', ('B001', 45877)); un trozo de booking → ('booking', …).
    ValueError si no es nada de eso.
    DNI y teléfono solo completos (dato personal: nada de fragmentos para recorrer la base).
    """
    t = (q or "").strip()
    if _RE_ID.match(t):
        return "id", int(t.lstrip("#"))
    if _RE_DNI.match(t):
        return "dni", t
    digitos = re.sub(r"[\s+()-]", "", t)
    if digitos.isdigit() and ((len(digitos) == 9 and digitos.startswith("9"))
                              or (len(digitos) == 11 and digitos.startswith("519"))):
        return "telefono", digitos if len(digitos) == 11 else "51" + digitos
    m = _RE_PEDIDO.match(t)
    if m:
        return "pedido", m.group(1)
    m = _RE_BOLETO.match(t)
    if m:
        return "boleto", (m.group(1).upper(), int(m.group(2)))
    if _RE_BOOKING.match(t) and re.search(r"[a-f-]", t, re.IGNORECASE):
        return "booking", t.lower()
    raise ValueError("Escribe el número de incidencia (#274), un pedido, el boleto (B001-45877), "
                     "el DNI o el celular completo, o parte del booking.")


# Mismo boleto aunque se escriba sin los ceros de JELAF: serie igual y número igual como entero.
_MISMO_BOLETO_SQL = ("instr({c}, '-') > 0 AND upper(trim(substr({c}, 1, instr({c}, '-') - 1))) = ? "
                     "AND CAST(trim(substr({c}, instr({c}, '-') + 1)) AS INTEGER) = ?")


def venta_de_boleto(serie: str, numero: int) -> dict | None:
    """
    La compra del bot que emitió ese boleto, para el buscador del panel: solo lo necesario para
    reconocerla (ruta, fechas, estado), sin datos del pasajero. None si el bot no lo emitió
    (p. ej. se vendió en boletería).
    """
    fila = db.consultar_uno(
        f"""
        SELECT b.nro_boleto, b.asiento, v.booking_id, v.estado, v.origen, v.destino, v.comprado_en, v.sale_en
        FROM boleto b JOIN venta v ON v.id = b.venta_id
        WHERE {_MISMO_BOLETO_SQL.format(c="b.nro_boleto")}
        ORDER BY v.id DESC LIMIT 1
        """, (serie, numero))
    if not fila:
        return None
    venta = db.fila_a_dict(fila)
    venta["incidencias"] = db.consultar_uno(
        "SELECT COUNT(*) FROM incidencia WHERE booking_id = ?", (venta["booking_id"],))[0] if venta["booking_id"] else 0
    return venta


def _bookings_de_pedido(pedido: str) -> list[str]:
    """Las compras que tuvieron ese pedido: el cobro vigente, uno anterior o el evento de pago."""
    ref = f"NIUBIZ-{pedido}"
    filas = db.consultar(
        """
        SELECT booking_id FROM pago
        WHERE pedido = ? OR yupy_transaction_id = ?
           OR EXISTS (SELECT 1 FROM json_each(COALESCE(transacciones_anteriores, '[]')) WHERE value = ?)
        UNION
        SELECT booking_id FROM evento
        WHERE paso = 'pago_iniciado' AND booking_id IS NOT NULL AND json_extract(detalle, '$.pedido') = ?
        LIMIT 50
        """, (pedido, ref, ref, pedido))
    return [f[0] for f in filas]


def buscar_incidencias(q: str | None, desde: str | None = None, hasta: str | None = None, *,
                       solo_abiertas: bool = False, limite: int = MAX_RESULTADOS_BUSQUEDA) -> list[dict]:
    """
    Buscador de la bandeja y de casos atendidos: por número de incidencia, pedido o
    booking, y/o por fecha en que ocurrió. Con un número busca también entre las
    cerradas (para el cliente que reclama días después). ValueError si `q` no se entiende.
    """
    filtros, params = [], []
    if q and q.strip():
        tipo, valor = interpretar_busqueda(q)
        if tipo == "id":
            filtros.append("id = ?")
            params.append(valor)
        elif tipo == "pedido":
            bookings = _bookings_de_pedido(str(valor))
            marcas = ",".join("?" * len(bookings))
            filtros.append("(json_extract(contexto, '$.pedido') = ? OR json_extract(contexto, '$.referencia_pago') = ?"
                           + (f" OR booking_id IN ({marcas})" if bookings else "") + ")")
            params += [valor, f"NIUBIZ-{valor}", *bookings]
        elif tipo == "telefono":
            filtros.append("(telefono = ? OR booking_id IN (SELECT booking_id FROM sesion_compra WHERE telefono = ?) "
                           "OR booking_id IN (SELECT booking_id FROM venta WHERE telefono = ?))")
            params += [valor, valor, valor]
        elif tipo == "boleto":
            serie, numero = valor
            filtros.append(
                f"(booking_id IN (SELECT v.booking_id FROM venta v JOIN boleto b ON b.venta_id = v.id "
                f"WHERE {_MISMO_BOLETO_SQL.format(c='b.nro_boleto')}) "
                f"OR id IN (SELECT incidencia_id FROM atencion WHERE {_MISMO_BOLETO_SQL.format(c='nro_boleto')}))")
            params += [serie, numero, serie, numero]
        elif tipo == "dni":
            filtros.append("booking_id IN (SELECT v.booking_id FROM venta v JOIN boleto b ON b.venta_id = v.id "
                           "WHERE b.documento = ?)")
            params.append(valor)
        else:
            filtros.append("lower(booking_id) LIKE ?")
            params.append(f"%{valor}%")
    if desde:
        filtros.append("ocurrido_en >= ?")
        params.append(desde)
    if hasta:
        filtros.append("ocurrido_en <= ?")
        params.append(hasta)
    if solo_abiertas:
        filtros.append("resuelta = 0")
    donde = " AND ".join(filtros) or "1 = 1"
    filas = db.consultar(
        f"""
        SELECT id, booking_id, telefono, tipo, severidad, mensaje, contexto, ocurrido_en, estado, resuelta,
               resuelta_en, repeticiones
        FROM incidencia WHERE {donde}
        ORDER BY resuelta, CASE severidad WHEN 'critica' THEN 0 WHEN 'grave' THEN 1 ELSE 2 END, ocurrido_en DESC
        LIMIT ?
        """, (*params, limite))
    return db.filas_a_dict(filas)
