"""Correo con los boletos: contenido (como el detalle de compra de la empresa), adjuntos y envío."""

from __future__ import annotations

import correo

VENTA = {
    "origen": "LIMA", "destino": "MOQUEGUA", "sale_en": "2026-08-21T15:00", "comprado_en": "2026-08-21T11:04:00",
    "monto_total": 290.0, "referencia_pago": "ZP000000057726", "comprobante": "boleta",
    "embarque_lugar": "TERMINAL ATOCONGO", "embarque_hora": "03:00PM",
    "boletos": [{"nombres": "Serafin", "paterno": "Cuyo", "materno": "Villegas", "asiento": "43",
                 "precio": 290.0, "nro_boleto": "F996-0010500", "documento": "00000001"}],
}
CFG = correo.ConfigCorreo(host="mail.ejemplo.com", puerto=465, usuario="boletos@ejemplo.com",
                          password="clave", remitente="boletos@ejemplo.com", nombre_remitente="Transportes Moquegua Turismo")


def _texto_html(msg) -> str:
    return msg.get_body(("html",)).get_content()


def test_correo_con_el_detalle_de_compra_y_un_pdf_por_boleto():
    msg = correo.armar(VENTA, [("boleto-F996-0010500.pdf", b"%PDF-1.4 x")], destinatario="cliente@ejemplo.com",
                       remitente=CFG.remitente, nombre_remitente=CFG.nombre_remitente)
    assert msg["To"] == "cliente@ejemplo.com" and "boletos@ejemplo.com" in msg["From"]
    assert "Lima" in msg["Subject"] and "Moquegua" in msg["Subject"]
    html = _texto_html(msg)
    # Formato de los correos de compra que dio la empresa de referencia (2026-10-14).
    for dato in ("¡Se realizó su compra con éxito!", "Estimado(a):", "SERAFIN CUYO VILLEGAS", "ZP000000057726",
                 "Total Neto:", "290.00", "LIMA - MOQUEGUA (21/08/2026 03:00PM)", "F996-0010500", "43",
                 "TERMINAL ATOCONGO", "03:00PM", "PANAMERICANA SUR", "Importante", "Gracias por su compra",
                 "terminos-pasajes.html"):
        assert dato in html, dato
    assert 'src="cid:' in html                                        # logo dentro del correo
    adjuntos = list(msg.iter_attachments())
    assert [a.get_filename() for a in adjuntos] == ["boleto-F996-0010500.pdf"]
    assert adjuntos[0].get_content_type() == "application/pdf"
    logo = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert len(logo) == 1 and logo[0]["Content-ID"]
    assert "SERAFIN CUYO VILLEGAS" in msg.get_body(("plain",)).get_content()


def test_numero_de_comprobante_enlaza_al_comprobante_electronico():
    venta = {**VENTA, "boletos": [{**VENTA["boletos"][0], "link_comprobante": "https://fe.ejemplo.com/x?id=1"}]}
    html = _texto_html(correo.armar(venta, [], destinatario="c@ejemplo.com", remitente="a@ejemplo.com",
                                    nombre_remitente="TMT"))
    assert 'href="https://fe.ejemplo.com/x?id=1"' in html


def test_factura_muestra_ruc_y_razon_social():
    venta = {**VENTA, "comprobante": "factura", "ruc_cliente": "20534857153", "razon_social": "EMPRESA CLIENTE S.A.C."}
    html = _texto_html(correo.armar(venta, [], destinatario="c@ejemplo.com", remitente="a@ejemplo.com",
                                    nombre_remitente="TMT"))
    assert "20534857153" in html and "EMPRESA CLIENTE S.A.C." in html


def test_los_datos_del_cliente_no_inyectan_html():
    venta = {**VENTA, "boletos": [{**VENTA["boletos"][0], "nombres": "<script>alert(1)</script>"}]}
    html = _texto_html(correo.armar(venta, [], destinatario="c@ejemplo.com", remitente="a@ejemplo.com",
                                    nombre_remitente="TMT"))
    assert "<script>" not in html and "&lt;SCRIPT&gt;" in html


def test_envio_por_ssl_con_login_y_sin_configuracion_no_envia(monkeypatch):
    enviados = []

    class SmtpFalso:
        def __init__(self, host, puerto, **k):
            self.host, self.puerto = host, puerto

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, usuario, clave):
            self.login_hecho = (usuario, clave)

        def send_message(self, msg):
            enviados.append((self.host, self.puerto, self.login_hecho, msg["To"]))
    monkeypatch.setattr(correo.smtplib, "SMTP_SSL", SmtpFalso)
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente,
                       nombre_remitente=CFG.nombre_remitente)
    assert correo.enviar(msg, CFG) == correo.Resultado(True)
    assert enviados == [("mail.ejemplo.com", 465, ("boletos@ejemplo.com", "clave"), "cliente@ejemplo.com")]
    sin = correo.ConfigCorreo(host="", puerto=465, usuario="", password="", remitente="", nombre_remitente="")
    r = correo.enviar(msg, sin)
    assert not r.ok and "SMTP" in r.error and r.causa == "servicio" and len(enviados) == 1


def test_direccion_rechazada_se_distingue_de_un_problema_del_servicio(monkeypatch):
    # Al cliente solo se le pide corregir el correo si el problema es SU dirección.
    class Rechaza:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def send_message(self, msg):
            raise correo.smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"No such user")})
    monkeypatch.setattr(correo.smtplib, "SMTP_SSL", Rechaza)
    msg = correo.armar(VENTA, [], destinatario="nadie@ejemplo.com", remitente="a@ejemplo.com", nombre_remitente="T")
    r = correo.enviar(msg, CFG)
    assert not r.ok and r.causa == "destinatario"

    class SinConexion(Rechaza):
        def __init__(self, *a, **k): raise OSError("sin red")
    monkeypatch.setattr(correo.smtplib, "SMTP_SSL", SinConexion)
    assert correo.enviar(msg, CFG).causa == "servicio"


def test_correo_valido():
    assert correo.correo_valido("cliente.uno@ejemplo.com.pe")
    assert not correo.correo_valido("sin-arroba") and not correo.correo_valido("a@b") and not correo.correo_valido("")
    assert not correo.correo_valido("a<b>@ejemplo.com")


# --- Copia oculta a la empresa, rechazos parciales y reintentos (2026-10-22) -------------- #
import smtplib   # noqa: E402

import pytest   # noqa: E402


def _smtp_que_graba(monkeypatch, *, falla=None, rechaza=None):
    """SMTP_SSL falso sobre la clase REAL: send_message arma los destinatarios (To, Cc y Bcc) como en producción."""
    visto = {"intentos": 0, "sobres": [], "textos": []}

    class Falso(smtplib.SMTP_SSL):
        def __init__(self, *a, **k):
            visto["intentos"] += 1
            if falla and visto["intentos"] <= falla[0]:
                raise falla[1]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, *a):
            return (235, b"ok")

        def ehlo_or_helo_if_needed(self):
            return None

        def has_extn(self, opt):
            return False

        def sendmail(self, from_addr, to_addrs, msg, *a, **k):
            visto["sobres"].append((from_addr, list(to_addrs)))
            visto["textos"].append(msg if isinstance(msg, str) else msg.decode("utf-8", "replace"))
            return dict(rechaza or {})
    monkeypatch.setattr(correo.smtplib, "SMTP_SSL", Falso)
    return visto


def test_la_copia_oculta_llega_a_la_empresa_y_el_cliente_no_la_ve(monkeypatch):
    visto = _smtp_que_graba(monkeypatch)
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente,
                       nombre_remitente=CFG.nombre_remitente, copia_oculta=("tuboleto@ejemplo.com",))
    assert correo.enviar(msg, CFG) == correo.Resultado(True)
    (de, para), = visto["sobres"]
    assert de == "boletos@ejemplo.com" and sorted(para) == ["cliente@ejemplo.com", "tuboleto@ejemplo.com"]
    assert "Bcc" not in visto["textos"][0] and "tuboleto@ejemplo.com" not in visto["textos"][0]   # el cliente no la ve


def test_sin_copia_oculta_o_si_el_comprador_es_la_propia_empresa_no_se_duplica():
    sin = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente="a@ejemplo.com", nombre_remitente="T")
    assert sin["Bcc"] is None
    propio = correo.armar(VENTA, [], destinatario="Tuboleto@Ejemplo.com", remitente="a@ejemplo.com", nombre_remitente="T",
                          copia_oculta=("tuboleto@ejemplo.com", "otra@ejemplo.com", "otra@ejemplo.com"))
    assert propio["Bcc"] == "otra@ejemplo.com"


def test_si_el_servidor_rechaza_al_cliente_pero_acepta_la_copia_NO_cuenta_como_enviado(monkeypatch):
    # send_message solo lanza si rechaza a TODOS; con la copia aceptada habría dicho «enviado» sin llegar al cliente.
    _smtp_que_graba(monkeypatch, rechaza={"cliente@ejemplo.com": (550, b"No such user")})
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente,
                       nombre_remitente=CFG.nombre_remitente, copia_oculta=("tuboleto@ejemplo.com",))
    r = correo.enviar(msg, CFG)
    assert not r.ok and r.causa == "destinatario"


def test_si_solo_rechaza_la_copia_el_cliente_si_la_recibio(monkeypatch):
    _smtp_que_graba(monkeypatch, rechaza={"tuboleto@ejemplo.com": (550, b"buzon lleno")})
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente,
                       nombre_remitente=CFG.nombre_remitente, copia_oculta=("tuboleto@ejemplo.com",))
    assert correo.enviar(msg, CFG).ok


def test_un_fallo_de_red_se_reintenta_y_el_boleto_sale(monkeypatch):
    visto = _smtp_que_graba(monkeypatch, falla=(2, OSError("tiempo agotado")))
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente, nombre_remitente="T")
    assert correo.enviar(msg, CFG).ok and visto["intentos"] == 3 and len(visto["sobres"]) == 1


def test_si_todos_los_intentos_fallan_se_informa_como_problema_del_servicio(monkeypatch):
    visto = _smtp_que_graba(monkeypatch, falla=(99, OSError("sin red")))
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente, nombre_remitente="T")
    r = correo.enviar(msg, CFG)
    assert not r.ok and r.causa == "servicio" and visto["intentos"] == correo.REINTENTOS + 1


@pytest.mark.parametrize("error", [
    smtplib.SMTPAuthenticationError(535, b"clave mala"),
    smtplib.SMTPRecipientsRefused({"x@ejemplo.com": (550, b"no existe")}),
    smtplib.SMTPResponseException(552, b"mensaje demasiado grande"),
])
def test_lo_que_no_se_arregla_reintentando_no_se_reintenta(monkeypatch, error):
    visto = _smtp_que_graba(monkeypatch, falla=(99, error))
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente, nombre_remitente="T")
    assert not correo.enviar(msg, CFG).ok and visto["intentos"] == 1


def test_un_rechazo_temporal_4xx_si_se_reintenta(monkeypatch):
    visto = _smtp_que_graba(monkeypatch, falla=(1, smtplib.SMTPResponseException(451, b"intenta luego")))
    msg = correo.armar(VENTA, [], destinatario="cliente@ejemplo.com", remitente=CFG.remitente, nombre_remitente="T")
    assert correo.enviar(msg, CFG).ok and visto["intentos"] == 2
