"""
Pago con Culqi (tarjeta y Yape con Culqi Checkout), con dobles (sin red).
Lo que importa: el cargo lo hace el servidor con SU monto, una sola vez por pedido,
y /confirmar emite solo con un cargo verificado (monto, moneda y pedido).
"""

from __future__ import annotations

import asyncio
import dataclasses
from decimal import Decimal

import pytest

import pagos_culqi
from limitador import Limitador
from paneles import consultas, db
from tests.test_venta import BOOKING, elegir_y_llenar

TOKEN = "tkn_test_AbC123xyz789"
TOKEN_YAPE = "ype_test_AbC123xyz789"


def correr(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def culqi_encendido(entorno_venta, monkeypatch):
    import dataclasses
    entorno_venta.culqi.configurado = True
    # Culqi exige un correo en el cargo: sin el del cliente se usa el de la empresa.
    api = entorno_venta.api
    monkeypatch.setattr(api, "CONFIG", dataclasses.replace(api.CONFIG, correo_remitente="ventas@empresa.test"))


async def abrir_sesion(c, asientos=("05",)):
    await elegir_y_llenar(c, asientos)
    r = await c.post("/api/v2/venta/culqi/sesion", json={"booking_id": BOOKING})
    assert r.status_code == 200, r.text
    return r.json()


async def cobrar(c, sesion, token=TOKEN, **extra):
    return await c.post("/api/v2/venta/culqi/cobrar",
                        json={"booking_id": BOOKING, "pedido": sesion["pedido"], "token": token, **extra})


def contar(sql, params=()):
    return db.consultar_uno(sql, params)[0]


# --------------------------------------------------------------------------- #
# Decisiones puras
# --------------------------------------------------------------------------- #
CARGO = {"object": "charge", "id": "chr_test_abc123456789", "amount": 12000, "currency_code": "PEN",
         "capture": True, "outcome": {"type": "venta_exitosa", "code": "AUT0000"},
         "metadata": {"pedido": "123456789012"},
         "source": {"id": TOKEN, "card_number": "411111******1111", "iin": {"card_brand": "Visa"}}}


def test_cargo_por_el_monto_exacto_es_valido():
    assert pagos_culqi.evaluar_cargo(CARGO, "123456789012", Decimal("120")) is None


@pytest.mark.parametrize("cambio, motivo", [
    ({"amount": 100}, "monto cobrado"),
    ({"currency_code": "USD"}, "moneda"),
    ({"metadata": {"pedido": "999999999999"}}, "otro pedido"),
    ({"capture": False}, "no está aprobado"),
    ({"outcome": {"type": "denegada"}}, "no está aprobado"),
    ({"object": "error"}, "no está aprobado"),
    ({"id": "xyz"}, "no está aprobado"),
])
def test_cargo_con_algo_distinto_no_se_acepta(cambio, motivo):
    assert motivo in pagos_culqi.evaluar_cargo({**CARGO, **cambio}, "123456789012", Decimal("120"))


def test_respuesta_ilegible_no_se_acepta():
    assert pagos_culqi.evaluar_cargo(None, "1", Decimal("1")) == "respuesta de Culqi ilegible"


def test_el_resumen_guarda_solo_los_4_ultimos_y_se_puede_reevaluar():
    resumen = pagos_culqi.resumen_cargo(CARGO)
    assert resumen["ultimos4"] == "1111" and resumen["BRAND"] == "Visa"
    assert "411111" not in str(resumen)
    assert pagos_culqi.evaluar_cargo(pagos_culqi.reconstruir(resumen), "123456789012", Decimal("120")) is None
    assert pagos_culqi.medio_tarjeta(resumen) == ("visa", "1111")


def test_centimos_y_forma_del_token():
    assert pagos_culqi.a_centimos(Decimal("120.50")) == 12050
    assert pagos_culqi.token_valido(TOKEN) and pagos_culqi.token_valido(TOKEN_YAPE)
    for malo in ("", "sk_" + "test_AbC123xyz789", "tkn_x", "tkn_test_a b c", "' OR 1=1"):
        assert not pagos_culqi.token_valido(malo)


# --------------------------------------------------------------------------- #
# Flujo con el backend
# --------------------------------------------------------------------------- #
def test_flujo_completo_cobra_el_monto_del_servidor_y_emite_una_vez(entorno_venta, cliente):
    async def escenario():
        sesion = await abrir_sesion(cliente)
        # Alguien manda otro monto y otra moneda en el cuerpo: se ignoran.
        r = await cobrar(cliente, sesion, monto=1, amount=100, currency_code="USD", email="otro@x.com")
        c1 = await cliente.post("/api/v2/venta/confirmar", json={"booking_id": BOOKING, "medio_pago": "CULQI"})
        c2 = await cliente.post("/api/v2/venta/confirmar", json={"booking_id": BOOKING, "medio_pago": "CULQI"})
        return sesion, r, c1, c2

    sesion, r, c1, c2 = correr(escenario())
    assert sesion["public_key"].startswith("pk_") and "sk_" not in str(sesion)
    assert sesion["monto_centimos"] == int(Decimal(str(sesion["monto_total"])) * 100)
    assert sesion["moneda"] == "PEN" and len(sesion["pedido"]) == 12
    assert r.status_code == 200 and r.json()["estado"] == "ok"
    [cargo] = entorno_venta.culqi.cargos
    assert cargo["token"] == TOKEN and cargo["pedido"] == sesion["pedido"]
    assert cargo["monto"] == Decimal(str(sesion["monto_total"])).quantize(Decimal("0.01"))
    assert cargo["email"] != "otro@x.com"
    assert c1.status_code == c2.status_code == 200 and c1.json() == c2.json()
    assert entorno_venta.jelaf.llamadas["grabar_venta"] == 1
    venta = consultas.venta_de_booking(BOOKING)
    assert venta["estado"] == "emitida" and venta["referencia_pago"] == sesion["referencia_pago"]
    assert consultas.pago_de_booking(BOOKING)["proveedor"] == "culqi"


def test_pago_con_yape_funciona_igual(entorno_venta, cliente):
    async def escenario():
        sesion = await abrir_sesion(cliente)
        r = await cobrar(cliente, sesion, token=TOKEN_YAPE)
        c = await cliente.post("/api/v2/venta/confirmar", json={"booking_id": BOOKING})
        return r, c
    r, c = correr(escenario())
    assert r.json()["estado"] == "ok" and c.status_code == 200
    assert entorno_venta.culqi.cargos[0]["token"] == TOKEN_YAPE


def test_doble_envio_cobra_una_sola_vez(entorno_venta, cliente):
    async def escenario():
        sesion = await abrir_sesion(cliente)
        return await asyncio.gather(cobrar(cliente, sesion), cobrar(cliente, sesion, token=TOKEN_YAPE))
    a, b = correr(escenario())
    assert len(entorno_venta.culqi.cargos) == 1
    assert a.json()["estado"] == b.json()["estado"] == "ok"


def test_pedido_que_ya_no_es_el_vigente_no_se_cobra(entorno_venta, cliente):
    async def escenario():
        vieja = await abrir_sesion(cliente)
        nueva = await cliente.post("/api/v2/venta/culqi/sesion", json={"booking_id": BOOKING})
        return nueva, await cobrar(cliente, vieja)
    nueva, r = correr(escenario())
    assert nueva.status_code == 200 and r.json()["estado"] == "vencido"
    assert entorno_venta.culqi.cargos == []


def test_tarjeta_rechazada_no_emite_y_no_guarda_la_tarjeta(entorno_venta, cliente):
    entorno_venta.culqi.rechazar = True

    async def escenario():
        sesion = await abrir_sesion(cliente)
        r = await cobrar(cliente, sesion)
        c = await cliente.post("/api/v2/venta/confirmar", json={"booking_id": BOOKING})
        return r, c
    r, c = correr(escenario())
    assert r.json()["estado"] == "denegado" and r.json()["mensaje"] == "La tarjeta fue rechazada."
    assert c.status_code == 402
    assert entorno_venta.jelaf.llamadas["grabar_venta"] == 0
    assert contar("SELECT COUNT(*) FROM incidencia WHERE tipo = 'pago_rechazado'") == 1


def test_cobro_por_otro_monto_no_emite_y_es_critico(entorno_venta, cliente):
    entorno_venta.culqi.monto_cobrado = 100

    async def escenario():
        sesion = await abrir_sesion(cliente)
        r = await cobrar(cliente, sesion)
        c = await cliente.post("/api/v2/venta/confirmar", json={"booking_id": BOOKING})
        return r, c
    r, c = correr(escenario())
    assert r.json()["estado"] == "denegado" and c.status_code == 402
    assert entorno_venta.jelaf.llamadas["grabar_venta"] == 0
    assert contar("SELECT COUNT(*) FROM incidencia WHERE tipo = 'pago_no_verificado' AND severidad = 'critica'") >= 1


def test_culqi_sin_respuesta_queda_por_conciliar(entorno_venta, cliente):
    entorno_venta.culqi.sin_respuesta = True

    async def escenario():
        sesion = await abrir_sesion(cliente)
        return await cobrar(cliente, sesion)
    r = correr(escenario())
    assert r.json()["estado"] == "error"
    assert contar("SELECT COUNT(*) FROM incidencia WHERE tipo = 'por_conciliar' AND severidad = 'critica'") == 1


def test_culqi_que_no_acepta_la_peticion_no_es_por_conciliar(entorno_venta, cliente):
    entorno_venta.culqi.no_cobro = True

    async def escenario():
        sesion = await abrir_sesion(cliente)
        return await cobrar(cliente, sesion)
    r = correr(escenario())
    assert r.json()["estado"] == "error"
    assert contar("SELECT COUNT(*) FROM incidencia WHERE tipo = 'por_conciliar'") == 0
    assert contar("SELECT COUNT(*) FROM incidencia WHERE tipo = 'pago_rechazado'") == 1


@pytest.mark.parametrize("token", ["", "sk_" + "test_AbC123xyz789", "tkn_x", "x" * 101])
def test_token_con_forma_rara_no_llama_a_culqi(entorno_venta, cliente, token):
    async def escenario():
        sesion = await abrir_sesion(cliente)
        return await cobrar(cliente, sesion, token=token)
    assert correr(escenario()).status_code in (409, 422)
    assert entorno_venta.culqi.cargos == []


def test_venta_ya_soltada_no_se_cobra(entorno_venta, cliente):
    async def escenario():
        sesion = await abrir_sesion(cliente)
        await entorno_venta.venta(BOOKING).liberar_y_resetear()      # el reaper soltó los asientos
        return await cobrar(cliente, sesion)
    r = correr(escenario())
    assert r.json()["estado"] == "vencido"
    assert entorno_venta.culqi.cargos == []


def test_sin_llaves_no_se_ofrece_ni_se_cobra(entorno_venta, cliente):
    entorno_venta.culqi.configurado = False

    async def escenario():
        await elegir_y_llenar(cliente, ("05",))
        s = await cliente.post("/api/v2/venta/culqi/sesion", json={"booking_id": BOOKING})
        m = await cliente.post("/api/v2/venta/monto", json={"booking_id": BOOKING})
        return s, m
    s, m = correr(escenario())
    assert s.status_code == 503 and m.json()["medios_pago"]["culqi"] is False


def test_pasarelas_desactivadas_por_env_se_apagan_pero_no_se_borran(entorno_venta, cliente, monkeypatch):
    api = entorno_venta.api
    monkeypatch.setattr(api, "CONFIG", dataclasses.replace(api.CONFIG, pasarelas_desactivadas=("yupy", "niubiz")))

    async def escenario():
        await elegir_y_llenar(cliente, ("05",))
        return await cliente.post("/api/v2/venta/monto", json={"booking_id": BOOKING})
    medios = correr(escenario()).json()["medios_pago"]
    assert medios == {"yupy": False, "niubiz": False, "culqi": True}


def test_apagada_desde_el_panel_no_abre_cobros_nuevos(entorno_venta, cliente):
    from paneles import registro
    registro.fijar_pasarela("culqi", False, "prueba")

    async def escenario():
        await elegir_y_llenar(cliente, ("05",))
        return await cliente.post("/api/v2/venta/culqi/sesion", json={"booking_id": BOOKING})
    assert correr(escenario()).status_code == 503


def test_limite_de_peticiones_por_ip(entorno_venta, cliente, monkeypatch):
    monkeypatch.setattr(entorno_venta.api, "_limite_culqi", Limitador(maximo=0, ventana_segundos=60))

    async def escenario():
        sesion = await abrir_sesion(cliente)
        return await cobrar(cliente, sesion)
    assert correr(escenario()).status_code == 429
    assert entorno_venta.culqi.cargos == []


def test_la_llave_secreta_no_sale_en_repr_ni_en_la_sesion():
    from config import Config
    campos = {f.name: f for f in dataclasses.fields(Config)}
    assert campos["culqi_secret_key"].repr is False


def test_base_antigua_con_check_en_pasarela_apagada_se_migra_y_conserva_filas(tmp_path, monkeypatch):
    import sqlite3
    ruta = tmp_path / "vieja.db"
    con = sqlite3.connect(ruta)
    con.execute("CREATE TABLE pasarela_apagada (medio TEXT PRIMARY KEY CHECK (medio IN ('yupy', 'niubiz')), "
                "motivo TEXT, apagada_en TEXT NOT NULL)")
    con.execute("INSERT INTO pasarela_apagada VALUES ('yupy', 'pausa', '2026-12-01T10:00:00')")
    con.commit(); con.close()
    monkeypatch.setattr(db, "RUTA_DB", ruta)
    db.init_db()
    db.init_db()                                   # idempotente
    assert db.consultar("SELECT medio, motivo FROM pasarela_apagada") == [{"medio": "yupy", "motivo": "pausa"}] \
        or [tuple(f) for f in db.consultar("SELECT medio, motivo FROM pasarela_apagada")] == [("yupy", "pausa")]
    db.escribir("INSERT INTO pasarela_apagada (medio, motivo, apagada_en) VALUES ('culqi', 'x', 't')")
