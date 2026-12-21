"""
Reglas PURAS de la atencion de incidencias: que acciones tiene cada tipo de
problema y que datos exige cada una para quedar registrada como solucion.

No toca la base; registro.registrar_atencion() las aplica antes de escribir.
"""

from __future__ import annotations

# accion → (resultado, etiqueta para el panel)
ACCIONES: dict[str, tuple[str, str]] = {
    "contacto": ("en_seguimiento", "Se contactó al cliente"),
    "ofrecio_asiento": ("en_seguimiento", "Se le ofreció otro asiento o viaje"),
    "nota": ("en_seguimiento", "Nota de seguimiento"),
    "compro_otro": ("resuelta", "Compró otro asiento o viaje"),
    "desistio": ("resuelta", "El cliente desistió de comprar"),
    "emitio_manual": ("resuelta", "Boleto emitido a mano en JELAF"),
    "devolucion": ("resuelta", "Devolución del pago"),
    "sin_accion": ("resuelta", "No requiere acción"),
    "otra": ("resuelta", "Otra solución"),
    "derivar": ("derivada", "Derivada"),
}

# El cliente pago (o pudo pagar): no se cierra sin dejar resuelto el dinero.
TIPOS_CON_PAGO = {"cobrado_sin_emitir", "por_conciliar", "pago_no_verificado",
                  "fallo_emision", "emision_conciliada", "pago_sin_confirmar",
                  "niubiz_aviso_descartado", "pago_reclamado"}

# No se sabe si hubo cobro: si el portal de la pasarela dice que no, no hay nada que hacer.
TIPOS_COBRO_DUDOSO = {"pago_no_verificado", "pago_sin_confirmar", "niubiz_aviso_descartado", "pago_reclamado"}

# El cliente no llego a pagar: se le ofrece otra opcion o desiste.
TIPOS_SIN_PAGO = {"asiento_no_disponible", "pool_ocupado", "sesion_liberada", "pago_rechazado"}

# Lo que respondió Niubiz al consultarlo desde la ficha (pagos_niubiz.veredicto_niubiz).
# Pagado: hay dinero del cliente. No pagado: Niubiz no tiene cobro (o lo anuló). Lo demás
# («sin respuesta») no decide nada.
VEREDICTOS_PAGADO = {"yape_pagado", "yape_otro_monto", "tarjeta_pagada", "tarjeta_otro_monto"}
VEREDICTOS_NO_PAGO = {"sin_pago", "yape_no_pagado", "tarjeta_rechazada", "yape_anulado"}
# Cierres de una crítica que dejan el dinero del cliente resuelto (o en manos de otra área).
# Con Niubiz «pagado», cualquier otro cierre («otra», «sin acción») vuelve a pedir una persona.
RESUELVEN_DINERO = {"emitio_manual", "devolucion", "compro_otro", "derivar"}

_COMUNES = ["contacto", "nota", "derivar", "otra"]

# Quien firma lo que el sistema cierra por su cuenta (atencion.atendido_por).
SISTEMA = "Sistema"

# Se agrupan: el mismo error de la misma compra es UNA incidencia con contador,
# no una por cada vez que el cliente toca el asiento ocupado.
SE_AGRUPAN = {"asiento_no_disponible", "pool_ocupado", "pago_rechazado"}

# Se cierran solas cuando esa compra termina en boleto (o el cliente vuelve a
# comprar el mismo viaje): ya no queda nada que resolver.
#   - Sin dinero de por medio: basta la compra terminada.
#   - pago_sin_confirmar / pago_reclamado (dinero dudoso): solo si es la MISMA compra
#     (o, para pago_sin_confirmar, la misma compra repetida por el mismo monto).
# Nunca se cierran solas: cobrado_sin_emitir, por_conciliar, fallo_emision,
# emision_conciliada, niubiz_aviso_descartado (hay dinero cobrado o un boleto por buscar).
SE_CIERRAN_CON_COMPRA_PROPIA = TIPOS_SIN_PAGO | {"pago_no_verificado", "pago_sin_confirmar", "pago_reclamado"}

# Colas de la bandeja (2026-10-22, docs/PLAN_BANDEJA_SOPORTE.md §2): por «¿alguien tiene que
# hacer algo?», no solo por severidad.
#   atender → siempre a la vista hasta que alguien la atiende (dinero o boleto de un cliente).
#   sistema → fallas sin cliente que frenan la venta: se ven agrupadas y se cierran juntas.
#   leve    → sin dinero: se agrupan por tipo y se archivan solas al cerrar el día, salvo
#             las que tienen una señal (ver consultas.senales_de_leves), que suben a «atender».
COLA_SISTEMA = {"jelaf_caido", "error_interno", "asiento_sin_precio", "yupy_simulacion_habilitada"}
COLA_ATENDER = TIPOS_CON_PAGO | {"venta_sin_nombre", "boleto_sin_numero", "fila_ambigua",
                                 "comprobante_jelaf", "correo_fallido"}
# La acción en pocas palabras, para la fila de la bandeja.
QUE_HACER = {
    "cobrado_sin_emitir": "Emitir a mano o devolver",
    "por_conciliar": "Revisar el plano en JELAF y el cobro",
    "pago_sin_confirmar": "Consultar el pago en Niubiz",
    "niubiz_aviso_descartado": "Consultar el pago en Niubiz",
    "pago_reclamado": "Ver la operación antes de emitir",
    "pago_no_verificado": "Ver el cobro en la pasarela",
    "fallo_emision": "Emitir a mano en JELAF",
    "emision_conciliada": "Buscar el n.º de boleto en JELAF",
    "boleto_sin_numero": "Revisar la venta en JELAF",
    "fila_ambigua": "Revisar la venta en JELAF",
    "venta_sin_nombre": "Corregir el nombre en JELAF",
    "comprobante_jelaf": "Reimprimir el comprobante en JELAF",
    "correo_fallido": "Reenviar los boletos",
    "jelaf_caido": "Ver si JELAF ya responde",
    "error_interno": "Derivar a desarrollo si se repite",
    "asiento_sin_precio": "Revisar la tarifa en JELAF",
    "yupy_simulacion_habilitada": "Cambiar la credencial de Yupy",
}


def cola_de(tipo: str, severidad: str) -> str:
    """atender | sistema | leve (sin contar las señales, que solo suben leves)."""
    if tipo in COLA_SISTEMA:
        return "sistema"
    if tipo in COLA_ATENDER or severidad in ("critica", "grave"):
        return "atender"
    return "leve"
SE_CIERRAN_CON_OTRA_COMPRA = TIPOS_SIN_PAGO | {"pago_sin_confirmar"}


def cierra_con_compra_propia(tipo: str, severidad: str) -> bool:
    """¿Se cierra sola si LA MISMA compra terminó en boleto? pago_no_verificado crítico (cobró otro monto) no."""
    if tipo == "pago_no_verificado" and severidad == "critica":
        return False
    return tipo in SE_CIERRAN_CON_COMPRA_PROPIA


def cierra_con_otra_compra(tipo: str) -> bool:
    """¿Se cierra sola si el mismo cliente volvió a comprar el mismo viaje en otra compra?"""
    return tipo in SE_CIERRAN_CON_OTRA_COMPRA


def acciones_para(tipo: str, severidad: str) -> list[str]:
    """Acciones permitidas para una incidencia, en el orden en que se ofrecen."""
    if tipo in TIPOS_CON_PAGO or severidad == "critica":
        acciones = ["emitio_manual", "compro_otro", "devolucion"] + _COMUNES
        if tipo in TIPOS_COBRO_DUDOSO:
            acciones.append("sin_accion")
        return acciones
    if tipo in TIPOS_SIN_PAGO:
        return ["ofrecio_asiento", "compro_otro", "desistio", "sin_accion"] + _COMUNES
    return ["sin_accion"] + _COMUNES


def validar(accion: str, tipo: str, severidad: str, datos: dict) -> str:
    """
    Comprueba que la accion aplica y trae lo que necesita. Devuelve el
    resultado (en_seguimiento | resuelta | derivada) o lanza ValueError con un
    mensaje para el panel.
    """
    if accion not in ACCIONES:
        raise ValueError("Acción desconocida.")
    if accion not in acciones_para(tipo, severidad):
        raise ValueError("Esa acción no aplica a este tipo de incidencia.")
    resultado = ACCIONES[accion][0]
    nota = (datos.get("nota") or "").strip()

    if accion == "emitio_manual" and not datos.get("nro_boleto"):
        raise ValueError("Escribe el número del boleto emitido en JELAF.")
    if accion == "compro_otro" and not (datos.get("nro_boleto") or datos.get("booking_nuevo")):
        raise ValueError("Escribe el número de boleto o el booking de la compra nueva.")
    if accion == "devolucion" and not (datos.get("referencia_devolucion") and datos.get("monto_devuelto_centimos")):
        raise ValueError("Escribe la referencia de la devolución en Yupy y el monto devuelto.")
    if accion == "derivar" and not datos.get("derivada_a"):
        raise ValueError("Indica a quién se deriva.")
    if accion in ("nota", "otra", "derivar") and not nota:
        raise ValueError("Escribe una nota con lo que se hizo.")
    # Un cobro sin boleto no se cierra con una frase suelta: queda el detalle.
    if severidad == "critica" and resultado != "en_seguimiento" and not nota:
        raise ValueError("En una incidencia crítica la nota es obligatoria.")
    return resultado


def resumen(accion: str, datos: dict) -> str:
    """Texto que queda en incidencia.nota_resolucion (compatibilidad con reportes viejos)."""
    partes = [ACCIONES[accion][1]]
    if datos.get("nro_boleto"):
        partes.append(f"boleto {datos['nro_boleto']}")
    if datos.get("booking_nuevo"):
        partes.append(f"compra {str(datos['booking_nuevo'])[:8]}")
    if datos.get("referencia_devolucion"):
        partes.append(f"devolución {datos['referencia_devolucion']}")
    if datos.get("derivada_a"):
        partes.append(f"→ {datos['derivada_a']}")
    texto = " · ".join(partes)
    nota = (datos.get("nota") or "").strip()
    return f"{texto}. {nota}" if nota else texto
