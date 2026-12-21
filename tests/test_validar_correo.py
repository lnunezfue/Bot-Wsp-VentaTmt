"""
Verificación del correo del cliente antes de enviarle los boletos (validar_correo.py).

Pedido del hosting del remitente (2026-11-16): validar los correos antes de enviar. Aquí se
demuestra, capa por capa, qué se rechaza, qué se sugiere y que ante cualquier fallo externo
(DNS, ZeroBounce) el correo PASA: una venta nunca se pierde por esta verificación.
Sin red: el DNS y el servicio externo son dobles.
"""
import dataclasses
import re
from pathlib import Path

import dns.exception
import dns.resolver
import pytest

import validar_correo as vc

RAIZ = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _caches_limpias():
    vc.limpiar_caches()
    yield
    vc.limpiar_caches()


# --------------------------------------------------------------------------- #
# Dobles de red
# --------------------------------------------------------------------------- #
class _Salida:
    def __init__(self, exchange):
        self.exchange = exchange


class ResolvedorFalso:
    """Responde según `tabla[(dominio, tipo)]`: lista (existe), "NXDOMAIN", "NOANSWER" o una excepción."""

    def __init__(self, tabla):
        self.tabla = tabla
        self.consultas = []

    def resolve(self, dominio, tipo):
        self.consultas.append((dominio, tipo))
        valor = self.tabla.get((dominio, tipo), "NXDOMAIN")
        if valor == "NXDOMAIN":
            raise dns.resolver.NXDOMAIN()
        if valor == "NOANSWER":
            raise dns.resolver.NoAnswer()
        if isinstance(valor, Exception):
            raise valor
        return valor


class HttpFalso:
    def __init__(self, respuesta=None, error=None):
        self.respuesta, self.error, self.llamadas = respuesta, error, []

    def get(self, url, params=None, timeout=None):
        self.llamadas.append((url, dict(params or {}), timeout))
        if self.error:
            raise self.error
        outer = self

        class R:
            def json(self):
                return outer.respuesta
        return R()


# --------------------------------------------------------------------------- #
# Capa 1: sintaxis
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("direccion", [
    "cliente@gmail.com", "ana.perez+boletos@empresa.com.pe", "a_b-c@sub.dominio.pe", "JUAN@GMAIL.COM",
])
def test_sintaxis_acepta_direcciones_normales(direccion):
    assert vc.sintaxis_ok(direccion)


@pytest.mark.parametrize("direccion", [
    "", "sin-arroba", "dos@@gmail.com", "a@b@gmail.com", "con espacio@gmail.com", "ana..perez@gmail.com",
    ".ana@gmail.com", "ana.@gmail.com", "ana@gmail", "ana@-gmail.com", "ana@gmail-.com", "ana@.com",
    "ana@gmail..com", "<script>@gmail.com", "a" * 70 + "@gmail.com",
])
def test_sintaxis_rechaza_direcciones_mal_formadas(direccion):
    v = vc.verificar(direccion, dns=False)
    assert not v.ok and v.motivo == "sintaxis" and v.capa == "sintaxis"


# --------------------------------------------------------------------------- #
# Capas 2 y 3: reservados y desechables
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("direccion", ["a@example.com", "a@example.org", "a@correo.test", "a@algo.invalid"])
def test_dominios_reservados_no_reciben_correo(direccion):
    v = vc.verificar(direccion, dns=False)
    assert not v.ok and v.motivo == "reservado"


@pytest.mark.parametrize("direccion", ["a@mailinator.com", "a@YOPMAIL.com", "a@buzon.mailinator.com", "a@10minutemail.com"])
def test_correos_temporales_se_rechazan(direccion):
    v = vc.verificar(direccion, dns=False)
    assert not v.ok and v.motivo == "desechable"
    assert "temporales" in v.mensaje


def test_un_dominio_normal_no_se_confunde_con_desechable():
    assert vc.es_desechable("gmail.com") is False
    assert vc.es_desechable("mimailinator.com") is False       # solo cuenta el dominio exacto o un subdominio


# --------------------------------------------------------------------------- #
# Capa 4: errores de tipeo
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("escrito,corregido", [
    ("ana@gmial.com", "ana@gmail.com"), ("ana@gmail.con", "ana@gmail.com"), ("ana@hotmal.com", "ana@hotmail.com"),
    ("ana@hotmail.con", "ana@hotmail.com"), ("ana@outlok.com", "ana@outlook.com"), ("ana@yaho.com", "ana@yahoo.com"),
])
def test_error_de_tipeo_conocido_se_rechaza_con_la_correccion(escrito, corregido):
    v = vc.verificar(escrito, dns=False)
    assert not v.ok and v.motivo == "error_tipeo" and v.sugerencia == corregido
    assert corregido in v.mensaje and "¿Quisiste decir" in v.mensaje
    assert vc.sintaxis_ok(v.sugerencia)


def test_la_sugerencia_conserva_la_parte_local_tal_cual():
    assert vc.verificar("Ana.Perez+x@Gmial.com", dns=False).sugerencia == "ana.perez+x@gmail.com"


def test_dominios_comunes_correctos_no_se_tocan():
    for dominio in vc.DOMINIOS_COMUNES:
        assert vc.sugerir_dominio(dominio) is None
        assert vc.error_conocido(dominio) is None


def test_sugerir_dominio_aproximado_solo_sugiere_y_nunca_rechaza():
    assert vc.sugerir_dominio("gmaail.com") == "gmail.com"           # parecido, no está en la lista de errores
    assert vc.verificar("ana@gmaail.com", dns=False).ok               # sin certeza no se rechaza
    assert vc.sugerir_dominio("empresa-transportes.com.pe") is None


def test_ningun_error_conocido_apunta_a_un_dominio_que_tambien_es_error():
    for malo, bueno in vc.ERRORES_CONOCIDOS.items():
        assert bueno in vc.DOMINIOS_COMUNES and malo not in vc.DOMINIOS_COMUNES


# --------------------------------------------------------------------------- #
# Capa 5: DNS
# --------------------------------------------------------------------------- #
def test_dominio_inexistente_se_rechaza():
    r = ResolvedorFalso({})                                           # todo NXDOMAIN
    v = vc.verificar("ana@no-existe-xyz.pe", resolvedor=r)
    assert not v.ok and v.motivo == "sin_servidor" and "no-existe-xyz.pe" in v.mensaje


def test_dominio_con_mx_se_acepta():
    r = ResolvedorFalso({("empresa.pe", "MX"): [_Salida("mx1.empresa.pe.")]})
    assert vc.verificar("ana@empresa.pe", resolvedor=r).ok


def test_sin_mx_se_prueba_el_registro_a_como_manda_smtp():
    r = ResolvedorFalso({("pequena.pe", "MX"): "NOANSWER", ("pequena.pe", "A"): [object()]})
    assert vc.verificar("ana@pequena.pe", resolvedor=r).ok
    assert [t for _, t in r.consultas] == ["MX", "A"]


def test_sin_mx_ni_a_ni_aaaa_se_rechaza():
    r = ResolvedorFalso({("vacio.pe", "MX"): "NOANSWER", ("vacio.pe", "A"): "NOANSWER",
                         ("vacio.pe", "AAAA"): "NOANSWER"})
    v = vc.verificar("ana@vacio.pe", resolvedor=r)
    assert not v.ok and v.motivo == "sin_servidor"


def test_mx_nulo_declara_que_el_dominio_no_recibe_correo():
    r = ResolvedorFalso({("nada.pe", "MX"): [_Salida(".")]})
    assert vc.verificar("ana@nada.pe", resolvedor=r).motivo == "sin_servidor"


@pytest.mark.parametrize("fallo", [dns.exception.Timeout(), dns.resolver.NoNameservers(), OSError("red caída"),
                                   RuntimeError("imprevisto")])
def test_si_el_dns_falla_el_correo_pasa(fallo):
    r = ResolvedorFalso({("empresa.pe", "MX"): fallo})
    assert vc.verificar("ana@empresa.pe", resolvedor=r).ok            # fallo abierto


def test_el_resultado_del_dns_se_recuerda_para_no_consultar_dos_veces():
    r = ResolvedorFalso({("empresa.pe", "MX"): [_Salida("mx.empresa.pe.")]})
    vc.verificar("a@empresa.pe", resolvedor=r)
    vc.verificar("b@empresa.pe", resolvedor=r)
    assert len(r.consultas) == 1


def test_un_fallo_del_dns_no_se_recuerda():
    r = ResolvedorFalso({("empresa.pe", "MX"): dns.exception.Timeout()})
    vc.verificar("a@empresa.pe", resolvedor=r)
    vc.verificar("b@empresa.pe", resolvedor=r)
    assert len(r.consultas) == 2                                      # se reintenta, no se da por bueno ni malo


def test_la_cache_del_dns_caduca():
    r = ResolvedorFalso({("empresa.pe", "MX"): [_Salida("mx.empresa.pe.")]})
    reloj = [1000.0]
    assert vc.tiene_servidor_correo("empresa.pe", resolvedor=r, reloj=lambda: reloj[0]) is True
    reloj[0] += vc._TTL_SI + 1
    assert vc.tiene_servidor_correo("empresa.pe", resolvedor=r, reloj=lambda: reloj[0]) is True
    assert len(r.consultas) == 2


def test_con_dns_apagado_no_se_consulta_nada():
    r = ResolvedorFalso({})
    assert vc.verificar("ana@lo-que-sea.pe", dns=False, resolvedor=r).ok
    assert r.consultas == []


# --------------------------------------------------------------------------- #
# Capa 6: servicio externo (ZeroBounce)
# --------------------------------------------------------------------------- #
def test_sin_clave_no_se_llama_al_servicio():
    http = HttpFalso({"status": "invalid"})
    assert vc.verificar("ana@gmail.com", dns=False, http=http).ok
    assert http.llamadas == []


def test_el_servicio_dice_que_el_buzon_no_existe():
    http = HttpFalso({"status": "invalid"})
    v = vc.verificar("noexiste@gmail.com", dns=False, clave_servicio="CLAVE", http=http)
    assert not v.ok and v.motivo == "rechazado_servicio"
    url, params, timeout = http.llamadas[0]
    assert url == vc.URL_ZEROBOUNCE and params == {"api_key": "CLAVE", "email": "noexiste@gmail.com"} and timeout <= 10


@pytest.mark.parametrize("estado", ["spamtrap", "abuse", "do_not_mail"])
def test_el_servicio_rechaza_tambien_estos_estados(estado):
    assert not vc.verificar("a@gmail.com", dns=False, clave_servicio="K", http=HttpFalso({"status": estado})).ok


@pytest.mark.parametrize("estado", ["valid", "catch-all", "unknown"])
def test_el_servicio_acepta_estos_estados(estado):
    assert vc.verificar("a@gmail.com", dns=False, clave_servicio="K", http=HttpFalso({"status": estado})).ok


@pytest.mark.parametrize("respuesta,error", [
    ({"error": "Invalid API key or your account ran out of credits"}, None),     # clave mala / sin saldo
    ({}, None), (["no es un dict"], None), (None, OSError("sin red")), (None, TimeoutError()),
])
def test_si_el_servicio_falla_o_no_hay_saldo_el_correo_pasa(respuesta, error):
    assert vc.verificar("a@gmail.com", dns=False, clave_servicio="K", http=HttpFalso(respuesta, error)).ok


def test_un_correo_ya_consultado_no_se_paga_otra_vez():
    http = HttpFalso({"status": "valid"})
    vc.verificar("a@gmail.com", dns=False, clave_servicio="K", http=http)
    vc.verificar("a@gmail.com", dns=False, clave_servicio="K", http=http)
    assert len(http.llamadas) == 1


def test_la_clave_no_aparece_en_los_registros(caplog):
    with caplog.at_level("DEBUG", logger="tmt.validar_correo"):
        vc.verificar("a@gmail.com", dns=False, clave_servicio="CLAVE-SECRETA", http=HttpFalso({"error": "x"}))
        vc.verificar("b@gmail.com", dns=False, clave_servicio="CLAVE-SECRETA", http=HttpFalso(None, OSError("sin red")))
    assert "CLAVE-SECRETA" not in caplog.text


def test_el_servicio_solo_se_consulta_si_las_capas_gratis_ya_pasaron():
    http = HttpFalso({"status": "valid"})
    assert not vc.verificar("a@gmial.com", dns=False, clave_servicio="K", http=http).ok       # tipeo
    assert not vc.verificar("a@mailinator.com", dns=False, clave_servicio="K", http=http).ok  # desechable
    assert http.llamadas == []                                                                  # no se gastó saldo


def test_verificar_nunca_lanza(monkeypatch):
    def explota(*a, **k):
        raise RuntimeError("bug imprevisto")
    monkeypatch.setattr(vc, "tiene_servidor_correo", explota)
    assert vc.verificar("ana@empresa.pe").ok


# --------------------------------------------------------------------------- #
# El mismo criterio en el navegador (frontend/verificar-correo.js)
# --------------------------------------------------------------------------- #
def test_la_lista_de_errores_del_navegador_es_la_del_servidor():
    js = (RAIZ / "frontend" / "verificar-correo.js").read_text(encoding="utf-8")
    bloque = js.split("var ERRORES = {", 1)[1].split("};", 1)[0]
    del_js = dict(re.findall(r"'([^']+)':\s*'([^']+)'", bloque))
    assert del_js == vc.ERRORES_CONOCIDOS


# --------------------------------------------------------------------------- #
# En el servidor (api_ventas): lo que ve el cliente
# --------------------------------------------------------------------------- #
from tests.test_venta import BOOKING, correr, elegir_y_llenar  # noqa: E402


def _con_dns(monkeypatch, api, tabla, **extra):
    monkeypatch.setattr(api, "CONFIG", dataclasses.replace(api.CONFIG, correo_verificar_dns=True, **extra))
    r = ResolvedorFalso(tabla)
    monkeypatch.setattr(vc, "_resolvedor", lambda timeout: r)
    return r


def test_contacto_rechaza_un_error_de_tipeo_con_la_correccion(entorno_venta, cliente):
    async def escenario():
        await elegir_y_llenar(cliente)
        return await cliente.post("/api/v2/venta/contacto", json={"booking_id": BOOKING, "correo": "ana@gmial.com"})
    r = correr(escenario())
    assert r.status_code == 422 and "ana@gmail.com" in r.json()["detail"]


def test_contacto_rechaza_dominio_que_no_existe(entorno_venta, cliente, monkeypatch):
    _con_dns(monkeypatch, entorno_venta.api, {})

    async def escenario():
        await elegir_y_llenar(cliente)
        return await cliente.post("/api/v2/venta/contacto", json={"booking_id": BOOKING, "correo": "ana@no-existe-xyz.pe"})
    r = correr(escenario())
    assert r.status_code == 422 and "no-existe-xyz.pe" in r.json()["detail"]


def test_contacto_acepta_un_correo_bueno_y_lo_guarda(entorno_venta, cliente, monkeypatch):
    _con_dns(monkeypatch, entorno_venta.api, {("empresa.pe", "MX"): [_Salida("mx.empresa.pe.")]})

    async def escenario():
        await elegir_y_llenar(cliente)
        return await cliente.post("/api/v2/venta/contacto", json={"booking_id": BOOKING, "correo": " Ana@Empresa.pe "})
    r = correr(escenario())
    assert r.status_code == 200 and r.json()["correo"] == "ana@empresa.pe"


def test_contacto_acepta_si_el_dns_no_responde(entorno_venta, cliente, monkeypatch):
    _con_dns(monkeypatch, entorno_venta.api, {("empresa.pe", "MX"): dns.exception.Timeout()})

    async def escenario():
        await elegir_y_llenar(cliente)
        return await cliente.post("/api/v2/venta/contacto", json={"booking_id": BOOKING, "correo": "ana@empresa.pe"})
    assert correr(escenario()).status_code == 200                    # la venta no se pierde


def test_contacto_con_servicio_externo_que_rechaza(entorno_venta, cliente, monkeypatch):
    api = entorno_venta.api
    monkeypatch.setattr(api, "CONFIG", dataclasses.replace(api.CONFIG, correo_verificador_clave="K"))
    monkeypatch.setattr(vc, "consultar_zerobounce", lambda direccion, clave, **kw: False)

    async def escenario():
        await elegir_y_llenar(cliente)
        return await cliente.post("/api/v2/venta/contacto", json={"booking_id": BOOKING, "correo": "noexiste@gmail.com"})
    r = correr(escenario())
    assert r.status_code == 422 and "no existe" in r.json()["detail"]


def test_reenviar_boletos_tambien_verifica_el_correo(entorno_venta, cliente):
    async def escenario():
        return await cliente.post("/api/v2/boleto/correo-reenviar", json={"booking_id": BOOKING, "correo": "ana@gmial.com"})
    r = correr(escenario())
    assert r.status_code == 422 and "ana@gmail.com" in r.json()["detail"]


async def _verificar(c, correo):
    return await c.post("/api/v2/venta/verificar-correo", json={"correo": correo})


def test_endpoint_de_aviso_responde_valido_o_con_sugerencia(entorno_venta, cliente):
    async def escenario():
        return (await _verificar(cliente, "ana@gmial.com"), await _verificar(cliente, "ana@gmail.com"),
                await _verificar(cliente, ""), await _verificar(cliente, "sin-arroba"),
                await _verificar(cliente, "a@mailinator.com"))
    tipeo, bueno, vacio, mal, temporal = correr(escenario())
    assert tipeo.status_code == 200
    assert tipeo.json() == {"status": "success", "valido": False, "motivo": "error_tipeo",
                            "mensaje": "¿Quisiste decir ana@gmail.com?", "sugerencia": "ana@gmail.com"}
    assert bueno.json()["valido"] is True and vacio.json()["valido"] is True
    assert mal.json()["motivo"] == "sintaxis" and temporal.json()["motivo"] == "desechable"


def test_endpoint_de_aviso_respeta_los_dominios_bloqueados(entorno_venta, cliente, monkeypatch):
    api = entorno_venta.api
    monkeypatch.setattr(api, "CONFIG", dataclasses.replace(api.CONFIG, correo_dominios_bloqueados=("hotmail",)))
    r = correr(_verificar(cliente, "ana@hotmail.com"))
    assert r.json()["valido"] is False and r.json()["motivo"] == "dominio_bloqueado"


def test_endpoint_de_aviso_tiene_limite_por_ip(entorno_venta, cliente):
    async def escenario():
        codigos = []
        for _ in range(35):
            codigos.append((await _verificar(cliente, "ana@gmail.com")).status_code)
        return codigos
    codigos = correr(escenario())
    assert codigos[:30] == [200] * 30 and 429 in codigos[30:]


def test_endpoint_de_aviso_no_acepta_basura(entorno_venta, cliente):
    async def escenario():
        return (await _verificar(cliente, "a" * 500), await _verificar(cliente, "<script>@x.com"))
    larga, html = correr(escenario())
    assert larga.status_code == 422 and html.status_code == 422


def test_el_endpoint_de_aviso_no_deja_rastro_en_los_paneles(entorno_venta, cliente):
    from paneles import consultas
    antes = consultas.ultimas_ventas(50)
    r = correr(_verificar(cliente, "ana@gmail.com"))
    assert r.status_code == 200 and consultas.ultimas_ventas(50) == antes
