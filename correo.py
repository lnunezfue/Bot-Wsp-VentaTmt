"""
correo.py — los boletos por correo (SMTP).

Por qué (2026-10-14): el navegador de WhatsApp no deja descargar archivos
(prueba real en pruebas_whatsapp/prueba-pdf). La pantalla final solo MUESTRA
el boleto y el PDF llega por correo, con el detalle de compra en el mismo
formato que usa la empresa (empresa, comprador, pedido, total, ruta y tabla
de pasajero / comprobante / asiento / precio / embarque).

- `armar`: el mensaje (HTML + texto + un PDF por boleto). Función pura.
- `enviar`: SMTP con SSL (465) o STARTTLS (587). ENVÍA UN CORREO REAL: los
  tests reemplazan smtplib. Nunca lanza; la clave nunca sale en el error.
"""

from __future__ import annotations

import html
import logging
import re
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid
from pathlib import Path

log = logging.getLogger("tmt.correo")

EMPRESA = "Empresa de Transportes Moquegua Turismo S.R.L."
TIMEOUT = 20
# Un fallo de red o del servidor de correo (tiempo agotado, 4xx) se reintenta: antes un solo
# tropiezo dejaba el boleto sin enviar. Pausa creciente (3 s, 6 s). Los tests la ponen en 0.
REINTENTOS = 2
PAUSA_REINTENTO_SEGUNDOS = 3
_CORREO = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}$")


def correo_valido(valor: str | None) -> bool:
    return bool(valor) and len(valor) <= 120 and bool(_CORREO.match(valor))


# Texto pedido por la empresa (2026-11-07), tal cual: se muestra al cliente y al panel.
MENSAJE_DOMINIO_BLOQUEADO = ("Por favor, utilice una cuenta de correo electrónico que no pertenezca a "
                             "Hotmail ni Outlook. Esta medida es temporal. Agradecemos su comprensión.")


def dominio_bloqueado(valor: str | None, bloqueados: tuple[str, ...]) -> bool:
    """
    ¿La dirección es de un dominio al que por ahora no se mandan boletos? (2026-11-07: los envíos
    a Hotmail/Outlook causaron la suspensión del buzón remitente). Cada entrada de `bloqueados`
    es un dominio exacto ("msn.com") o, sin punto, un nombre que vale con cualquier terminación
    ("hotmail" = hotmail.com, hotmail.es, hotmail.com.pe...). Un subdominio ajeno
    ("empresa.live.com") no cuenta.
    """
    dominio = (valor or "").rpartition("@")[2].strip().lower()
    if not dominio or "@" not in (valor or ""):
        return False
    primera = dominio.split(".", 1)[0]
    return any(dominio == b if "." in b else primera == b for b in bloqueados)


@dataclass(frozen=True)
class ConfigCorreo:
    host: str
    puerto: int
    usuario: str
    password: str
    remitente: str
    nombre_remitente: str

    @property
    def configurado(self) -> bool:
        return bool(self.host and self.usuario and self.password and self.remitente)


def _fecha(iso: str | None) -> tuple[str, str]:
    """'2026-08-21T15:00' → ('21/08/2026', '15:00')."""
    fecha, _, hora = str(iso or "").partition("T")
    partes = fecha.split("-")
    return ("/".join(reversed(partes)) if len(partes) == 3 else fecha), hora[:5]


def _nombre(b: dict) -> str:
    return " ".join(str(x) for x in (b.get("nombres"), b.get("paterno"), b.get("materno")) if x).upper()


def _soles(valor) -> str:
    try:
        return f"{float(valor or 0):.2f}"
    except (TypeError, ValueError):
        return "0.00"


# Colores del logo de TMT (recursos/logo.png).
VERDE_OSCURO = "#00663B"
VERDE = "#009120"
AMARILLO = "#FFB800"
RUTA_LOGO = Path(__file__).resolve().parent / "recursos" / "logo.png"

# Dirección de cada terminal de embarque, por ciudad de origen. Datos que pasó
# la empresa (correos de compra de referencia, 2026-10-14); las que faltan
# quedan en blanco hasta tenerlas: no se inventan.
DIRECCIONES_EMBARQUE = {
    "TACNA": "AV. HIPÓLITO UNANUE S/N INT. 06, TERMINAL MANUEL A. ODRÍA",
    "LIMA": "AV. PANAMERICANA SUR KM 11.300, COUNTER 24, VÍA AUXILIAR, SAN JUAN DE MIRAFLORES",
}


def direccion_embarque(origen: str, embarque: str) -> str:
    """La de Lima es la de Atocongo: a quien sube en otro punto no se le manda ahí (N70-SN)."""
    if origen == "LIMA" and embarque != "LIMA" and "ATOCONGO" not in embarque:
        return ""
    return DIRECCIONES_EMBARQUE.get(origen, "")


# Condiciones resumidas (las mismas de la ventana de Términos de la compra).
IMPORTANTE = (
    "En este correo te adjuntamos tu(s) boleto(s) en PDF. El comprobante electrónico también se puede "
    "consultar con el enlace de su número.",
    "Preséntate 30 minutos antes de la hora de viaje con tu boleto (impreso o en el celular) y tu documento "
    "de identidad físico. Si no llegas a tiempo, pierdes el boleto y el asiento se libera.",
    "Cambios y postergaciones: solo el titular, de forma presencial, hasta 4 horas antes del viaje, con su "
    "documento y su boleto. Por fuerza mayor, por WhatsApp al 953 954 708 (5:00 a. m. – 11:00 p. m.) dentro "
    "del mismo plazo.",
    "Una vez emitido el boleto no hay devolución por errores en los datos. Solo se devuelve si la empresa "
    "anula el servicio o te reubica y no aceptas la reubicación.",
    "Los menores de edad que viajan solos necesitan autorización notarial. Las gestantes desde los 8 meses, "
    "certificado médico de viaje.",
    "Equipaje de mano hasta 8 kg; de bodega hasta 20 kg sin costo (2 piezas).",
)


def _hora_ampm(hhmm: str) -> str:
    """'15:00' → '03:00PM'; si ya viene con AM/PM, igual."""
    texto = str(hhmm or "").strip()
    if not texto or "M" in texto.upper():
        return texto.upper().replace(" ", "")
    try:
        h, m = (int(x) for x in texto.split(":")[:2])
    except ValueError:
        return texto
    return f"{(h % 12) or 12:02d}:{m:02d}{'PM' if h >= 12 else 'AM'}"


def armar(venta: dict, adjuntos: list[tuple[str, bytes]], *, destinatario: str,
          remitente: str, nombre_remitente: str,
          url_terminos: str = "https://transportesmoquegua.com/terminos-pasajes.html",
          copia_oculta: tuple[str, ...] = ()) -> EmailMessage:
    """
    venta: fila de `venta` con sus `boletos` (consultas.venta_de_booking).
    Formato de los correos de compra que la empresa dio de referencia: cabecera
    con logo y "¡Se realizó su compra con éxito!", comprador, pedido y total,
    ruta con fecha, tabla de boletos, total neto, "Importante" y despedida.

    copia_oculta: direcciones de la empresa que reciben el MISMO correo en copia oculta (BCC): el
    cliente no las ve y la empresa comprueba que el boleto salió. Si coincide con el comprador, se omite.
    """
    e = html.escape
    boletos = venta.get("boletos") or []
    comprador = _nombre(boletos[0]) if boletos else ""
    fecha_compra, hora_compra = _fecha(venta.get("comprado_en"))
    fecha_viaje, hora_viaje = _fecha(venta.get("sale_en"))
    origen = str(venta.get("origen") or "").upper()
    ruta = f"{origen} - {str(venta.get('destino') or '').upper()}"
    embarque = str(venta.get("embarque_lugar") or origen).upper()
    hora_embarque = _hora_ampm(venta.get("embarque_hora") or hora_viaje)
    direccion = direccion_embarque(origen, embarque)
    arribo = str(venta.get("arribo_lugar") or venta.get("destino") or "").upper()
    factura = venta.get("comprobante") == "factura"
    total = _soles(venta.get("monto_total"))
    logo_cid = make_msgid(domain="transportesmoquegua.com")
    hay_logo = RUTA_LOGO.exists()

    celda = "padding:10px 6px;border-top:1px solid #e3e3e3;font-size:13px;color:#555;vertical-align:middle"
    cabecera = f"padding:10px 6px;font-size:13px;font-weight:bold;color:{VERDE_OSCURO};text-align:left"

    def comprobante(b: dict) -> str:
        nro = e(str(b.get("nro_boleto") or "Por confirmar"))
        link = str(b.get("link_comprobante") or "")
        return (f'<a href="{e(link)}" style="color:{VERDE};text-decoration:underline">{nro}</a>'
                if link.startswith("https://") else nro)

    filas = "".join(
        "<tr>"
        f'<td style="{celda}">{e(_nombre(b))}</td>'
        f'<td style="{celda};text-align:center">{comprobante(b)}</td>'
        f'<td style="{celda};text-align:center">{e(str(b.get("asiento") or ""))}</td>'
        f'<td style="{celda};text-align:center">{_soles(b.get("precio"))}</td>'
        f'<td style="{celda};text-align:center">{e(embarque)}</td>'
        f'<td style="{celda};text-align:center">{e(direccion)}</td>'
        f'<td style="{celda};text-align:center">{e(hora_embarque)}</td>'
        f'<td style="{celda};text-align:center">{e(arribo)}</td>'
        "</tr>"
        for b in boletos
    )
    datos_factura = (
        f'<tr><td style="padding:2px 0"><b>RUC:</b> {e(str(venta.get("ruc_cliente") or ""))}</td>'
        f'<td style="padding:2px 0;text-align:right"><b>Razón social:</b> {e(str(venta.get("razon_social") or ""))}</td></tr>'
        if factura else ""
    )
    puntos = "".join(f'<li style="margin:0 0 10px">{e(p)}</li>' for p in IMPORTANTE) + (
        '<li style="margin:0 0 10px">Al recibir este comprobante aceptas los términos y condiciones del '
        f'contrato de transporte, publicados en nuestra <a href="{e(url_terminos)}" style="color:{VERDE};'
        'font-weight:bold">página web</a>.</li>')
    logo = (f'<img src="cid:{logo_cid[1:-1]}" alt="Transportes Moquegua Turismo" width="180" '
            'style="display:block;margin:0 auto 14px;width:180px;height:auto">' if hay_logo else "")

    cuerpo_html = f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head><body style="margin:0;padding:20px 0;background:#f4f4f4">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f4f4"><tr><td align="center">
<table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;font-family:Arial,Helvetica,sans-serif;color:#333">
 <tr><td style="background:#fff;border:1px solid #9e9e9e;border-radius:6px;overflow:hidden">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
   <tr><td style="background:#e6e6e6;padding:24px 20px;text-align:center">
     {logo}<h1 style="margin:0;font-size:26px;color:#111">¡Se realizó su compra con éxito!</h1></td></tr>
   <tr><td style="padding:18px 28px 6px;text-align:center">
     <p style="margin:0 0 6px;font-size:15px;font-weight:bold;color:#666">Estimado(a):</p>
     <p style="margin:0 0 16px;font-size:26px;font-weight:bold;color:{VERDE_OSCURO}">{e(comprador)}</p></td></tr>
   <tr><td style="padding:0 28px 16px">
     <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="font-size:13px;color:#666">
       <tr><td style="padding:2px 0"><b>N° Pedido:</b> {e(str(venta.get("referencia_pago") or ""))}</td>
           <td style="padding:2px 0;text-align:right"><b>Fecha Transacción:</b> {e(fecha_compra)}</td></tr>
       <tr><td style="padding:2px 0"><b>Total Neto:</b> S/ {total}</td>
           <td style="padding:2px 0;text-align:right"><b>Hora Transacción:</b> {e(_hora_ampm(hora_compra))}</td></tr>
       {datos_factura}
     </table></td></tr>
   <tr><td style="background:#e6e6e6;padding:14px 20px;text-align:center;font-size:20px;font-weight:bold;color:#111">
     {e(ruta)} ({e(fecha_viaje)} {e(_hora_ampm(hora_viaje))})</td></tr>
   <tr><td style="padding:14px 16px 4px">
     <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">
       <tr><th style="{cabecera}">Pasajero</th><th style="{cabecera};text-align:center">Comprobante</th>
           <th style="{cabecera};text-align:center">Asiento</th><th style="{cabecera};text-align:center">Precio S/</th>
           <th style="{cabecera};text-align:center">Embarque</th><th style="{cabecera};text-align:center">Dirección</th>
           <th style="{cabecera};text-align:center">Hora Embarque</th>
           <th style="{cabecera};text-align:center">Arribo</th></tr>
       {filas}
     </table></td></tr>
   <tr><td style="padding:18px 20px 26px;text-align:center;font-size:20px;color:#111">
     <b>Total Neto:</b> S/ {total}</td></tr>
  </table></td></tr>
 <tr><td style="padding:22px 4px 0">
   <h2 style="margin:0 0 12px;font-size:20px;color:{VERDE_OSCURO}">Importante</h2>
   <ul style="margin:0;padding-left:20px;font-size:13px;line-height:1.5;color:#555">{puntos}</ul>
   <p style="margin:18px 0 0;font-size:15px;font-weight:bold;font-style:italic;color:#777">Gracias por su compra</p>
 </td></tr>
</table></td></tr></table></body></html>"""

    texto = "\n".join([
        "¡Se realizó su compra con éxito!", "", f"Estimado(a): {comprador}", "",
        f"N° Pedido: {venta.get('referencia_pago') or ''}",
        f"Fecha y hora de la transacción: {fecha_compra} {_hora_ampm(hora_compra)}",
        f"Total Neto: S/ {total}", "",
        f"{ruta} ({fecha_viaje} {_hora_ampm(hora_viaje)})",
        *[f"- {_nombre(b)} | {b.get('nro_boleto') or 'Por confirmar'} | Asiento {b.get('asiento')} | "
          f"S/ {_soles(b.get('precio'))} | {embarque} {direccion} {hora_embarque} | Arribo {arribo}" for b in boletos],
        "", "IMPORTANTE", *[f"- {p}" for p in IMPORTANTE],
        f"- Términos y condiciones: {url_terminos}", "", "Gracias por su compra",
    ])

    msg = EmailMessage()
    msg["Subject"] = (f"Tus boletos: {str(venta.get('origen') or '').title()} → "
                      f"{str(venta.get('destino') or '').title()}, {fecha_viaje}")
    msg["From"] = formataddr((nombre_remitente, remitente))
    msg["To"] = destinatario
    copias = [c for c in dict.fromkeys(copia_oculta) if c and c.lower() != destinatario.lower()]
    if copias:
        msg["Bcc"] = ", ".join(copias)       # smtplib lo usa para el sobre y lo quita de lo que envía
    msg["Message-ID"] = make_msgid(domain=remitente.rpartition("@")[2] or None)
    msg.set_content(texto)
    msg.add_alternative(cuerpo_html, subtype="html")
    if hay_logo:
        # El logo va dentro del correo (cid:), no como enlace: Gmail y Outlook bloquean las imágenes remotas.
        msg.get_payload()[1].add_related(RUTA_LOGO.read_bytes(), maintype="image", subtype="png",
                                         cid=logo_cid, filename="logo.png", disposition="inline")
    for nombre, datos in adjuntos:
        msg.add_attachment(datos, maintype="application", subtype="pdf", filename=nombre)
    return msg


@dataclass(frozen=True)
class Resultado:
    """
    ok, error (para el log y el panel; sin claves) y causa:
      "destinatario" = el servidor rechazó la dirección: el cliente puede corregirla.
      "servicio"     = problema nuestro (configuración, clave, red): no es culpa del cliente.
    Un correo mal escrito con dominio válido se acepta y rebota DESPUÉS: no se ve aquí.
    """
    ok: bool
    error: str | None = None
    causa: str | None = None


def _enviar_por_smtp(s: smtplib.SMTP, msg: EmailMessage) -> None:
    """
    send_message solo lanza si el servidor rechaza a TODOS los destinatarios; si rechaza a uno
    y acepta a otro (p. ej. el cliente rechazado y la copia de la empresa aceptada) devuelve
    el rechazado y NO lanza. Aquí eso cuenta como fallo del cliente, no como enviado.
    """
    rechazados = s.send_message(msg) or {}
    comprador = {a.lower() for _, a in getaddresses(msg.get_all("To", []))}
    if comprador & {str(a).lower() for a in rechazados}:
        raise smtplib.SMTPRecipientsRefused(rechazados)
    if rechazados:
        log.warning("El servidor rechazó la copia de control (%d dirección/es); el cliente sí la recibió.", len(rechazados))


def _intentar_enviar(msg: EmailMessage, cfg: ConfigCorreo) -> tuple[Resultado, bool]:
    """Un intento de envío. Devuelve (resultado, ¿vale la pena reintentar?)."""
    contexto = ssl.create_default_context()
    try:
        if cfg.puerto == 465:
            with smtplib.SMTP_SSL(cfg.host, cfg.puerto, timeout=TIMEOUT, context=contexto) as s:
                s.login(cfg.usuario, cfg.password)
                _enviar_por_smtp(s, msg)
        else:
            with smtplib.SMTP(cfg.host, cfg.puerto, timeout=TIMEOUT) as s:
                s.starttls(context=contexto)
                s.login(cfg.usuario, cfg.password)
                _enviar_por_smtp(s, msg)
    except smtplib.SMTPAuthenticationError:
        return Resultado(False, "El servidor de correo rechazó el usuario o la clave (SMTP_USUARIO/SMTP_PASSWORD).",
                         "servicio"), False
    except smtplib.SMTPRecipientsRefused:
        return Resultado(False, "El servidor de correo rechazó la dirección del cliente.", "destinatario"), False
    except smtplib.SMTPResponseException as e:
        # 4xx: el servidor pidió volver a intentar; 5xx: rechazo definitivo (mensaje enorme, política...).
        return Resultado(False, f"No se pudo enviar el correo ({type(e).__name__} {e.smtp_code}).", "servicio"), e.smtp_code < 500
    except (smtplib.SMTPException, OSError) as e:
        return Resultado(False, f"No se pudo enviar el correo ({type(e).__name__}).", "servicio"), True
    return Resultado(True), False


def enviar(msg: EmailMessage, cfg: ConfigCorreo) -> Resultado:
    """
    ENVÍA UN CORREO REAL. 465 = SSL directo; otro puerto = STARTTLS. Nunca lanza.
    Reintenta (hasta REINTENTOS veces, con pausa) los fallos de red o temporales del servidor;
    no reintenta una clave mala ni una dirección rechazada. Bloquea mientras espera: se llama
    desde un hilo (asyncio.to_thread), nunca desde el bucle de la app.
    """
    if not cfg.configurado:
        return Resultado(False, "Faltan SMTP_HOST, SMTP_USUARIO, SMTP_PASSWORD o CORREO_REMITENTE.", "servicio")
    resultado = Resultado(False, "No se pudo enviar el correo.", "servicio")
    for intento in range(REINTENTOS + 1):
        if intento:
            time.sleep(PAUSA_REINTENTO_SEGUNDOS * intento)
        resultado, reintentar = _intentar_enviar(msg, cfg)
        if resultado.ok or not reintentar:
            break
        log.warning("Correo: intento %d de %d falló (%s).", intento + 1, REINTENTOS + 1, resultado.error)
    return resultado
