/*
 * verificar-correo.js — ayuda al cliente al escribir su correo (2026-11-21).
 *
 * Por qué: el hosting del remitente exige validar los correos antes de enviar (cada rebote daña la
 * reputación del buzón). Este archivo AVISA mientras el cliente escribe ("¿Quisiste decir
 * ...@gmail.com?") y le deja corregir con un toque. NO decide nada: quien rechaza un correo malo es
 * el servidor (POST /api/v2/venta/contacto), así que esta ayuda no se puede usar para saltarse la
 * verificación, y si falla (sin red, bloqueada) la compra sigue igual.
 *
 * Uso: una línea en cada página con un campo de correo, después de config.js:
 *     <script src="verificar-correo.js"></script>
 * Se engancha solo a todo <input type="email"> (también a los que la página crea después).
 */
(function () {
  'use strict';

  // Errores de tipeo conocidos: MISMA lista que ERRORES_CONOCIDOS de validar_correo.py (una prueba
  // comprueba que no se desfasen). Evita una consulta al servidor para los casos más comunes.
  var ERRORES = {
    'gmial.com': 'gmail.com', 'gmai.com': 'gmail.com', 'gmal.com': 'gmail.com', 'gmil.com': 'gmail.com',
    'gnail.com': 'gmail.com', 'gamil.com': 'gmail.com', 'gmaill.com': 'gmail.com', 'gmails.com': 'gmail.com',
    'gmail.con': 'gmail.com', 'gmail.co': 'gmail.com', 'gmail.cm': 'gmail.com', 'gmail.om': 'gmail.com',
    'gmail.comm': 'gmail.com', 'gmail.vom': 'gmail.com', 'gmail.coom': 'gmail.com', 'gmail.cim': 'gmail.com',
    'gmail.xom': 'gmail.com', 'gmeil.com': 'gmail.com', 'gmaol.com': 'gmail.com', 'ggmail.com': 'gmail.com',
    'gmail.clm': 'gmail.com', 'gmail.ccom': 'gmail.com', 'gmail.ocm': 'gmail.com',
    'hotmal.com': 'hotmail.com', 'hotmial.com': 'hotmail.com', 'hotmai.com': 'hotmail.com',
    'hotmil.com': 'hotmail.com', 'hormail.com': 'hotmail.com', 'hotmaill.com': 'hotmail.com',
    'hotmail.con': 'hotmail.com', 'hotmail.co': 'hotmail.com', 'hotmail.cm': 'hotmail.com',
    'hotmail.om': 'hotmail.com', 'hotmail.comm': 'hotmail.com', 'hotmailcom': 'hotmail.com',
    'outlok.com': 'outlook.com', 'outllook.com': 'outlook.com', 'outlook.con': 'outlook.com',
    'outlook.co': 'outlook.com', 'outloo.com': 'outlook.com', 'outlook.cm': 'outlook.com',
    'yaho.com': 'yahoo.com', 'yahooo.com': 'yahoo.com', 'yhoo.com': 'yahoo.com', 'yahoo.con': 'yahoo.com',
    'yahoo.co': 'yahoo.com', 'yaoo.com': 'yahoo.com', 'yahoo.cm': 'yahoo.com', 'yahho.com': 'yahoo.com',
    'iclod.com': 'icloud.com', 'icloud.con': 'icloud.com', 'iclould.com': 'icloud.com', 'icoud.com': 'icloud.com'
  };

  var T = window.TMT || {};
  var API = T.API_BASE_URL || '';
  var AVISO = 'tmt-aviso-correo';
  var ultimo = new WeakMap();     // campo -> último valor ya consultado

  function aviso(campo) {
    var el = campo.parentNode && campo.parentNode.querySelector('.' + AVISO);
    if (!el) {
      el = document.createElement('p');
      el.className = AVISO + ' text-xs mt-1';
      el.setAttribute('role', 'status');
      el.style.color = '#fbbf24';
      campo.insertAdjacentElement('afterend', el);
    }
    return el;
  }

  function limpiar(campo) {
    var el = campo.parentNode && campo.parentNode.querySelector('.' + AVISO);
    if (el) { el.textContent = ''; el.style.display = 'none'; }
  }

  function mostrar(campo, mensaje, sugerencia) {
    var el = aviso(campo);
    el.style.display = '';
    el.textContent = mensaje + ' ';
    if (sugerencia) {
      var boton = document.createElement('button');
      boton.type = 'button';
      boton.textContent = 'Usar ' + sugerencia;
      boton.style.cssText = 'text-decoration:underline;font-weight:600;color:inherit;background:none;border:0;padding:0;cursor:pointer';
      boton.addEventListener('click', function () {
        campo.value = sugerencia;
        ultimo.set(campo, sugerencia);
        campo.dispatchEvent(new Event('input', { bubbles: true }));
        campo.dispatchEvent(new Event('change', { bubbles: true }));
        limpiar(campo);
      });
      el.appendChild(boton);
    }
  }

  // Parte local: sin red. Devuelve {mensaje, sugerencia} o null.
  function revisarLocal(valor) {
    var partes = valor.split('@');
    if (partes.length !== 2 || !partes[0]) return null;
    var corregido = ERRORES[partes[1]];
    if (!corregido) return null;
    var sugerida = partes[0] + '@' + corregido;
    return { mensaje: '¿Quisiste decir ' + sugerida + '?', sugerencia: sugerida };
  }

  function revisar(campo) {
    var valor = (campo.value || '').trim().toLowerCase();
    if (valor === ultimo.get(campo)) return;
    ultimo.set(campo, valor);
    limpiar(campo);
    if (!valor || valor.indexOf('@') < 1 || valor.indexOf('.') < 0) return;

    var local = revisarLocal(valor);
    if (local) { mostrar(campo, local.mensaje, local.sugerencia); return; }
    if (!API) return;

    fetch(API + '/api/v2/venta/verificar-correo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ correo: valor })
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
      // Si el cliente siguió escribiendo mientras tanto, esta respuesta ya no le sirve.
      if (!d || d.valido !== false || (campo.value || '').trim().toLowerCase() !== valor) return;
      mostrar(campo, d.mensaje || 'Revisa tu correo.', d.sugerencia || null);
    }).catch(function () { /* sin red: la compra sigue, el servidor revisa al guardar */ });
  }

  // Delegación: sirve también para los campos que la página crea después (un pasajero por tarjeta).
  document.addEventListener('focusout', function (e) {
    var campo = e.target;
    if (campo && campo.tagName === 'INPUT' && campo.type === 'email') revisar(campo);
  });
})();
