# Verificación del correo del cliente (2026-11-21)

**Por qué.** El hosting del buzón remitente exige validar los correos antes de enviar: cada rebote
(dirección inexistente, error de tipeo) daña la reputación del remitente. Es un problema distinto del de
SPF/DKIM/DMARC (esos registros DNS siguen siendo necesarios para que Hotmail/Outlook acepten el correo).

**Dónde está.** `validar_correo.py` (la lógica), `api_ventas.py` (`/api/v2/venta/contacto`,
`/api/v2/boleto/correo-reenviar` y `/api/v2/venta/verificar-correo`), `frontend/verificar-correo.js`
(el aviso mientras el cliente escribe) y `tests/test_validar_correo.py` (la prueba de cada regla).

## Capas (en orden; la primera que rechaza decide)

| # | Capa | Qué rechaza | Costo |
|---|---|---|---|
| 1 | `sintaxis` | forma inválida: sin `@`, espacios, puntos dobles, dominio sin punto... | gratis |
| 2 | `reservado` | `example.com/.org/.net`, `*.test`, `*.invalid`, `*.local`... | gratis |
| 3 | `desechable` | correos temporales (mailinator, yopmail, 10minutemail...) | gratis |
| 4 | `error_tipeo` | errores conocidos (`gmial.com`, `hotmail.con`...): responde `¿Quisiste decir ana@gmail.com?` | gratis |
| 5 | `sin_servidor` | el dominio no existe o no recibe correo (DNS: MX; si no hay, A/AAAA; MX nulo) | gratis |
| 6 | `rechazado_servicio` | ZeroBounce dice que el buzón no existe | de pago, **opcional** |

**Fallo abierto.** Si el DNS o ZeroBounce no responden (o falta `dnspython`, o se acabó el saldo), el
correo pasa. Una venta nunca se pierde por esta verificación.

**El servidor decide.** El navegador solo avisa (`verificar-correo.js`); el rechazo real ocurre al
guardar el correo (`/venta/contacto`) y al reenviar boletos. Responde `422` con el mensaje para el cliente.

## Configuración (`.env`)

| Variable | Defecto | Qué hace |
|---|---|---|
| `CORREO_VERIFICAR_DNS` | `1` en producción, `0` en desarrollo | Consulta DNS (capa 5). |
| `CORREO_VERIFICADOR_CLAVE` | vacío (apagado) | API key de ZeroBounce (capa 6). Vacía = no se llama a nadie. |

Dependencia nueva: `dnspython` (`venv/bin/pip install -r requirements.txt`). Sin ella la capa 5 se omite.

## ZeroBounce (capa 6): POR VALIDAR

Los nombres de los campos (`status`: valid / invalid / catch-all / unknown / spamtrap / abuse / do_not_mail,
`error` cuando falla la clave o el saldo) salen de la documentación pública, no de una prueba con la
cuenta de TMT. Antes de encenderla con clientes reales, probar una vez con la clave real y revisar que un
correo inexistente salga rechazado. Cada correo consultado se recuerda 7 días en memoria para no pagarlo dos
veces; al reiniciar el servicio la memoria se vacía. Solo recibe la dirección (ni nombre ni datos de la venta).

## Aviso en el formulario

Añadir `<script src="verificar-correo.js"></script>` después de `config.js` en cada página con un campo de
correo (hoy `datos-pasajeros.html` y `resumen-compra.html`) y subir `verificar-correo.js` junto a ellas
(carpeta plana, como el resto de `/beta/`). Se engancha solo a todo `<input type="email">`.

## Verificación

`python -m pytest tests/test_validar_correo.py` (sin red: el DNS y ZeroBounce son dobles).
