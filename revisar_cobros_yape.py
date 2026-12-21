"""
revisar_cobros_yape.py — ¿Hay clientes que pagaron con Yape y se quedaron sin boleto?

Un Yape pagado dentro del formulario de Niubiz se cobra SIN que nuestro servidor
autorice ni reciba aviso (N63-SN: la #274 y la compra del 17/10 16:29). Este
script cruza cada cobro de Niubiz de la base de los paneles que NO terminó en
boleto con la consulta de Yape de Niubiz (QR Manager) y lista los que Niubiz
marca como pagados (TP). Sirve para encontrar los casos escondidos entre las
incidencias leves ANTES de archivarlas (docs/PLAN_BANDEJA_SOPORTE.md, fase 0).

SOLO LECTURA: no cobra, no emite, no anula, no escribe en la base. No muestra
nombres, teléfonos ni tarjetas: booking (8 primeros), pedido, monto, operación,
fecha y las incidencias de esa compra. Lo ejecuta el usuario en el servidor:

    python revisar_cobros_yape.py                     # últimos 14 días
    python revisar_cobros_yape.py --desde 2026-10-01 --hasta 2026-10-22

Toca la API REAL de Niubiz (solo consultas, un token por día consultado).
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import timedelta
from decimal import Decimal

import pagos_niubiz
import privacidad
from paneles import consultas, db, tiempo


def cobros_sin_boleto(desde: str, hasta: str) -> list[dict]:
    """Cobros de Niubiz creados en el rango cuya compra no tiene una venta emitida."""
    filas = db.consultar(
        """
        SELECT p.* FROM pago p
        WHERE COALESCE(p.proveedor, 'yupy') = 'niubiz'
          AND p.creado_en BETWEEN ? AND ?
          AND NOT EXISTS (SELECT 1 FROM venta v WHERE v.booking_id = p.booking_id AND v.estado = 'emitida')
        ORDER BY p.creado_en
        """, (f"{desde}T00:00:00", f"{hasta}T23:59:59"))
    return db.filas_a_dict(filas)


def revisar(consultar_yape, desde: str, hasta: str) -> dict:
    """
    consultar_yape(dia) → transacciones de Yape del día (ClienteNiubiz.transacciones_yape).
    Devuelve {"pagados": [...], "revisados": n, "dias_sin_respuesta": [...]}.
    """
    cobros = cobros_sin_boleto(desde, hasta)
    por_dia: dict[str, list[dict] | None] = {}
    for dia in sorted({d for c in cobros for d in consultas.dias_del_pago(c)}):
        try:
            por_dia[dia] = consultar_yape(dia)
        except pagos_niubiz.ErrorNiubiz:
            por_dia[dia] = None
    pagados = []
    for c in cobros:
        pedidos = consultas.pedidos_de_pago(c)
        dias = consultas.dias_del_pago(c)
        intentos = pagos_niubiz.yape_de_pedidos([t for d in dias for t in (por_dia.get(d) or [])], pedidos)
        monto = (Decimal(c["monto_centimos"]) / 100).quantize(Decimal("0.01"))
        v = pagos_niubiz.veredicto_niubiz(intentos, None, monto)
        if v["estado"] not in ("yape_pagado", "yape_otro_monto"):
            continue
        incidencias = db.filas_a_dict(db.consultar(
            "SELECT id, tipo, severidad, estado FROM incidencia WHERE booking_id = ? ORDER BY id", (c["booking_id"],)))
        pagados.append({"booking": privacidad.booking(c["booking_id"]), "pedidos": pedidos, "monto": monto,
                        "veredicto": v, "incidencias": incidencias})
    return {"pagados": pagados, "revisados": len(cobros),
            "dias_sin_respuesta": sorted(d for d, lista in por_dia.items() if lista is None)}


def main() -> int:
    import config  # carga el .env del servidor
    config.configurar_salida_utf8()

    p = argparse.ArgumentParser(description="Cobros de Yape sin boleto (solo lectura).")
    p.add_argument("--desde", default=(tiempo.hoy() - timedelta(days=13)).isoformat(), help="AAAA-MM-DD")
    p.add_argument("--hasta", default=tiempo.hoy().isoformat(), help="AAAA-MM-DD")
    args = p.parse_args()
    if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", f) for f in (args.desde, args.hasta)):
        print("Fechas en formato AAAA-MM-DD.")
        return 2

    cfg = config.cargar(exigir_jelaf=False)
    niubiz = pagos_niubiz.ClienteNiubiz(cfg.niubiz_base_url, cfg.niubiz_merchant_id, cfg.niubiz_usuario, cfg.niubiz_password)
    if not niubiz.configurado:
        print("Faltan NIUBIZ_MERCHANT_ID / NIUBIZ_USUARIO / NIUBIZ_PASSWORD en el .env.")
        return 2
    print(f"Base: {db.RUTA_DB}   Niubiz: {niubiz.base_url}   rango: {args.desde} → {args.hasta}\n")
    r = revisar(niubiz.transacciones_yape, args.desde, args.hasta)
    print(f"Cobros de Niubiz sin boleto revisados: {r['revisados']}")
    if r["dias_sin_respuesta"]:
        print(f"OJO: Niubiz no respondió para {', '.join(r['dias_sin_respuesta'])}: esos días NO quedaron revisados.")
    if not r["pagados"]:
        print("\nNingún Yape pagado sin boleto en este rango.")
        return 0
    print(f"\n{len(r['pagados'])} cobro(s) que Niubiz marca como PAGADOS y no tienen boleto:\n")
    for x in r["pagados"]:
        v = x["veredicto"]
        incs = ", ".join(f"#{i['id']} {i['tipo']} ({i['estado']})" for i in x["incidencias"]) or "sin incidencia"
        print(f"  {x['booking']}  pedido {', '.join(x['pedidos'])}  S/ {x['monto']}  {v['titulo']}: {v['detalle']}")
        print(f"      incidencias: {incs}")
    print("\nCada uno: buscar el pedido en el panel (Incidencias → buscador) y emitir a mano o devolver.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
