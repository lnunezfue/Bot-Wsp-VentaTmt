"""Usuarios del panel: ingreso, sesiones, permisos por sección y administración de usuarios."""

from __future__ import annotations

import inspect

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from limitador import Limitador
from paneles import api_paneles, db, usuarios
from paneles.api_paneles import router

MAESTRA = {"X-Paneles-Token": "clave-panel-prueba"}
CLAVE_USUARIOS = "clave-usuarios-prueba"       # PANELES_CLAVE_USUARIOS de conftest
CLAVE_PASARELAS = "clave-pasarelas-prueba"
PWD = "Clave-segura-123"
URL = "/api/paneles"


@pytest.fixture
def panel(monkeypatch):
    # El límite por IP es de módulo: sin esto, los ingresos de un test cuentan para el siguiente.
    monkeypatch.setattr(api_paneles, "_limite_ingreso", Limitador(maximo=1000, ventana_segundos=600))
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _crear(usuario="ana", permisos=("ventas",), nombre="Ana Pérez", clave=PWD):
    return usuarios.crear(usuario, nombre, clave, list(permisos))


def _entrar(panel, usuario="ana", clave=PWD):
    r = panel.post(f"{URL}/usuarios/ingresar", json={"usuario": usuario, "contrasena": clave})
    assert r.status_code == 200, r.text
    return {"X-Paneles-Token": r.json()["token"]}


# --- Contraseñas y validaciones ---------------------------------------------------- #
def test_la_contrasena_se_guarda_con_hash_y_sal():
    uid = _crear()
    guardado = db.consultar_uno("SELECT clave_hash FROM usuario_panel WHERE id = ?", (uid,))["clave_hash"]
    assert PWD not in guardado and guardado.startswith("scrypt$")
    assert usuarios.verificar_clave(PWD, guardado) and not usuarios.verificar_clave(PWD + "x", guardado)
    assert usuarios.hash_clave(PWD) != usuarios.hash_clave(PWD)            # sal distinta cada vez


@pytest.mark.parametrize("clave", ["corta", "1234567890123", "ana", "x" * 200])
def test_contrasenas_debiles_se_rechazan(clave):
    with pytest.raises(ValueError):
        usuarios.crear("ana", "Ana Pérez", clave, ["ventas"])


@pytest.mark.parametrize("usuario", ["", "a", "con espacio", "ñandú", "x" * 31])
def test_usuarios_invalidos_se_rechazan(usuario):
    with pytest.raises(ValueError):
        usuarios.crear(usuario, "Ana Pérez", PWD, ["ventas"])


def test_permisos_validos_y_sin_duplicados():
    assert usuarios.validar_permisos(["fidelizacion", "ventas", "ventas"]) == ["ventas", "fidelizacion"]
    for malo in ([], ["inventada"], "ventas", None):
        with pytest.raises(ValueError):
            usuarios.validar_permisos(malo)


def test_usuario_duplicado_sin_importar_mayusculas():
    _crear("ana")
    with pytest.raises(ValueError, match="ya existe"):
        _crear("ANA")


# --- Ingreso y sesiones --------------------------------------------------------------- #
def test_ingreso_correcto_entrega_un_token_que_no_se_guarda_en_claro(panel):
    _crear()
    r = panel.post(f"{URL}/usuarios/ingresar", json={"usuario": "ANA", "contrasena": PWD}).json()
    assert r["usuario"]["permisos"] == ["ventas"] and r["token"]
    filas = db.consultar("SELECT token_hash FROM sesion_panel")
    assert len(filas) == 1 and filas[0]["token_hash"] != r["token"] and len(filas[0]["token_hash"]) == 64
    assert usuarios.sesion(r["token"])["usuario"] == "ana"


def test_mismo_error_si_el_usuario_no_existe_o_la_clave_es_mala(panel):
    _crear()
    a = panel.post(f"{URL}/usuarios/ingresar", json={"usuario": "ana", "contrasena": "mala-clave-1"})
    b = panel.post(f"{URL}/usuarios/ingresar", json={"usuario": "nadie", "contrasena": "mala-clave-1"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_cinco_fallos_bloquean_la_cuenta_aunque_luego_acierte():
    _crear()
    for _ in range(usuarios.MAX_INTENTOS):
        with pytest.raises(PermissionError):
            usuarios.ingresar("ana", "mala-clave-1")
    with pytest.raises(PermissionError):
        usuarios.ingresar("ana", PWD)                                        # bloqueada: ni con la buena
    db.escribir("UPDATE usuario_panel SET bloqueado_hasta = ?", ("2000-01-01T00:00:00",))   # pasó el bloqueo
    assert usuarios.ingresar("ana", PWD)[0]


def test_un_acierto_borra_los_intentos_fallidos():
    _crear()
    for _ in range(usuarios.MAX_INTENTOS - 1):
        with pytest.raises(PermissionError):
            usuarios.ingresar("ana", "mala-clave-1")
    usuarios.ingresar("ana", PWD)
    assert db.consultar_uno("SELECT intentos_fallidos FROM usuario_panel")[0] == 0


def test_usuario_desactivado_no_entra(panel):
    uid = _crear()
    usuarios.actualizar(uid, activo=False)
    assert panel.post(f"{URL}/usuarios/ingresar", json={"usuario": "ana", "contrasena": PWD}).status_code == 401


def test_el_limite_por_ip_frena_la_fuerza_bruta(monkeypatch):
    monkeypatch.setattr(api_paneles, "_limite_ingreso", Limitador(maximo=3, ventana_segundos=600))
    app = FastAPI(); app.include_router(router)
    c = TestClient(app)
    codigos = [c.post(f"{URL}/usuarios/ingresar", json={"usuario": "x", "contrasena": "y"}).status_code for _ in range(5)]
    assert codigos == [401, 401, 401, 429, 429]


def test_sesion_vencida_o_inventada_no_vale(panel):
    _crear()
    h = _entrar(panel)
    assert panel.get(f"{URL}/ventas", headers=h).status_code == 200
    db.escribir("UPDATE sesion_panel SET expira_en = ?", ("2000-01-01T00:00:00",))
    assert panel.get(f"{URL}/ventas", headers=h).status_code == 401
    assert panel.get(f"{URL}/ventas", headers={"X-Paneles-Token": "inventado"}).status_code == 401
    assert panel.get(f"{URL}/ventas").status_code == 401


def test_salir_cierra_la_sesion(panel):
    _crear()
    h = _entrar(panel)
    assert panel.post(f"{URL}/usuarios/salir", headers=h).status_code == 200
    assert panel.get(f"{URL}/ventas", headers=h).status_code == 401


def test_yo_dice_las_secciones_de_cada_quien(panel):
    _crear(permisos=("ventas", "fidelizacion"))
    d = panel.get(f"{URL}/usuarios/yo", headers=_entrar(panel)).json()
    assert (d["maestro"], d["permisos"]) == (False, ["ventas", "fidelizacion"])
    m = panel.get(f"{URL}/usuarios/yo", headers=MAESTRA).json()
    assert m["maestro"] is True and set(m["permisos"]) == set(usuarios.SECCIONES)
    assert panel.get(f"{URL}/usuarios/yo").status_code == 401


# --- Permisos por sección --------------------------------------------------------------- #
LECTURAS = {                                    # ruta -> sección que la protege
    "/ventas": "ventas", "/ventas/heatmap": "ventas",
    "/incidencias": "incidencias", "/abandonos": "incidencias", "/atenciones": "incidencias",
    "/fidelizacion": "fidelizacion", "/top-compradores": "fidelizacion", "/bonos": "fidelizacion",
    "/admin/ciudades": "admin", "/admin/pasarelas": "admin", "/admin/boton-compra": "admin",
    "/salud": "sistema", "/usuarios": "usuarios",
}


@pytest.mark.parametrize("permisos", [("ventas",), ("incidencias",), ("ventas", "fidelizacion"),
                                      ("sistema", "admin"), ("usuarios",)])
def test_cada_usuario_ve_solo_sus_secciones(panel, permisos):
    _crear(permisos=permisos)
    h = _entrar(panel)
    for ruta, seccion in LECTURAS.items():
        esperado = 200 if seccion in permisos else 403
        assert panel.get(URL + ruta, headers=h).status_code == esperado, (ruta, permisos)


def test_la_clave_maestra_ve_todo(panel):
    for ruta in LECTURAS:
        assert panel.get(URL + ruta, headers=MAESTRA).status_code == 200, ruta


def test_todo_endpoint_del_panel_declara_su_seccion():
    """Negar por defecto: un endpoint nuevo sin _verificar(...) haría fallar esta prueba."""
    publicos = {"/api/paneles/evento", "/api/paneles/codigos/validar", "/api/paneles/usuarios/ingresar"}
    for r in router.routes:
        if r.path in publicos:
            continue
        assert "_verificar(" in inspect.getsource(r.endpoint), f"{r.path} no revisa el acceso"


def test_quitar_una_casilla_surte_efecto_al_instante(panel):
    uid = _crear(permisos=("ventas", "fidelizacion"))
    h = _entrar(panel)
    assert panel.get(f"{URL}/fidelizacion", headers=h).status_code == 200
    usuarios.actualizar(uid, permisos=["ventas"])
    assert panel.get(f"{URL}/fidelizacion", headers=h).status_code == 403
    assert panel.get(f"{URL}/ventas", headers=h).status_code == 200


def test_desactivar_o_cambiar_la_clave_cierra_las_sesiones(panel):
    uid = _crear()
    h = _entrar(panel)
    usuarios.actualizar(uid, clave="Otra-clave-segura-9")
    assert panel.get(f"{URL}/ventas", headers=h).status_code == 401
    h2 = _entrar(panel, clave="Otra-clave-segura-9")
    usuarios.actualizar(uid, activo=False)
    assert panel.get(f"{URL}/ventas", headers=h2).status_code == 401


def test_un_usuario_de_administracion_igual_necesita_la_clave_de_la_accion(panel):
    _crear(permisos=("admin",))
    h = _entrar(panel)
    r = panel.post(f"{URL}/admin/boton-compra", json={"activa": False}, headers=h)
    assert r.status_code == 403
    assert panel.post(f"{URL}/admin/boton-compra", json={"activa": False, "clave": CLAVE_PASARELAS},
                      headers=h).status_code == 200


def test_el_diagnostico_de_api_ventas_pide_la_seccion_sistema():
    from fastapi import HTTPException
    _crear(permisos=("ventas",)); _crear("bea", permisos=("sistema",), nombre="Bea Díaz")
    t_ventas = usuarios.ingresar("ana", PWD)[0]; t_sistema = usuarios.ingresar("bea", PWD)[0]
    with pytest.raises(HTTPException) as e:
        api_paneles.exigir_token(t_ventas)
    assert e.value.status_code == 403
    api_paneles.exigir_token(t_sistema); api_paneles.exigir_token("clave-panel-prueba")


# --- Administrar usuarios ---------------------------------------------------------------- #
def _alta(panel, h, **extra):
    cuerpo = {"usuario": "luis", "nombre": "Luis Soto", "contrasena": PWD, "permisos": ["ventas"],
              "clave": CLAVE_USUARIOS, **extra}
    return panel.post(f"{URL}/usuarios", json=cuerpo, headers=h)


def test_la_maestra_crea_y_lista_usuarios_sin_mostrar_hashes(panel):
    assert _alta(panel, MAESTRA).status_code == 200
    d = panel.get(f"{URL}/usuarios", headers=MAESTRA).json()
    assert [u["usuario"] for u in d["usuarios"]] == ["luis"] and "clave_hash" not in str(d)
    assert {s["clave"] for s in d["secciones"]} == set(usuarios.SECCIONES)
    assert panel.post(f"{URL}/usuarios/ingresar", json={"usuario": "luis", "contrasena": PWD}).status_code == 200


def test_crear_usuarios_pide_la_clave_de_la_accion(panel, monkeypatch):
    for clave in ("", "equivocada", CLAVE_PASARELAS):
        assert _alta(panel, MAESTRA, clave=clave).status_code == 403, clave
    assert usuarios.listar() == []
    monkeypatch.delenv("PANELES_CLAVE_USUARIOS")
    r = _alta(panel, MAESTRA, clave="x")
    assert r.status_code == 503 and "PANELES_CLAVE_USUARIOS" in r.json()["detail"]


def test_quien_no_tiene_la_seccion_usuarios_no_puede_crear_aunque_sepa_la_clave(panel):
    _crear(permisos=("ventas", "admin"))
    assert _alta(panel, _entrar(panel)).status_code == 403
    assert usuarios.listar()[0]["usuario"] == "ana" and len(usuarios.listar()) == 1


def test_errores_de_validacion_son_400_con_mensaje(panel):
    assert _alta(panel, MAESTRA, contrasena="corta").status_code == 400
    assert _alta(panel, MAESTRA, permisos=[]).status_code == 400
    assert _alta(panel, MAESTRA).status_code == 200
    r = _alta(panel, MAESTRA)
    assert r.status_code == 400 and "ya existe" in r.json()["detail"]


def test_cambiar_un_usuario_desde_el_panel(panel):
    uid = _crear("pedro", nombre="Pedro Gil")
    r = panel.post(f"{URL}/usuarios/{uid}", json={"permisos": ["ventas", "incidencias"], "nombre": "Pedro G.",
                                                  "clave": CLAVE_USUARIOS}, headers=MAESTRA)
    assert r.status_code == 200
    u = usuarios.obtener(uid)
    assert (u["permisos"], u["nombre"]) == (["ventas", "incidencias"], "Pedro G.")
    assert panel.post(f"{URL}/usuarios/9999", json={"nombre": "Nadie", "clave": CLAVE_USUARIOS},
                      headers=MAESTRA).status_code == 404
    assert panel.post(f"{URL}/usuarios/{uid}", json={"activo": False}, headers=MAESTRA).status_code == 403


def test_nadie_se_desactiva_ni_se_quita_usuarios_a_si_mismo(panel):
    uid = _crear(permisos=("usuarios", "ventas"))
    h = _entrar(panel)
    for cambio in ({"activo": False}, {"permisos": ["ventas"]}):
        r = panel.post(f"{URL}/usuarios/{uid}", json={**cambio, "clave": CLAVE_USUARIOS}, headers=h)
        assert r.status_code == 400, cambio
    assert usuarios.obtener(uid)["activo"] is True


def test_cada_quien_cambia_su_contrasena_y_vuelve_a_entrar(panel):
    _crear()
    h = _entrar(panel)
    assert panel.post(f"{URL}/usuarios/mi-clave", json={"actual": "equivocada-123", "nueva": "Nueva-clave-456"},
                      headers=h).status_code == 400
    assert panel.post(f"{URL}/usuarios/mi-clave", json={"actual": PWD, "nueva": "corta"}, headers=h).status_code == 400
    assert panel.post(f"{URL}/usuarios/mi-clave", json={"actual": PWD, "nueva": "Nueva-clave-456"},
                      headers=h).status_code == 200
    assert panel.get(f"{URL}/ventas", headers=h).status_code == 401             # sesiones cerradas
    _entrar(panel, clave="Nueva-clave-456")
    assert panel.post(f"{URL}/usuarios/mi-clave", json={"actual": "a", "nueva": "b"}, headers=MAESTRA).status_code == 400
