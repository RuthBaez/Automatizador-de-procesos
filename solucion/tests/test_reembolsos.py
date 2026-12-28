import base64
import csv
import re
import sqlite3
from datetime import datetime, timedelta

import pytest
import requests

from reembolsos import auditoria, correo, db, erp, extraccion, ia, maestros, pruebas, reglas
from reembolsos.motor import ErrorNegocio, Motor

T0 = datetime(2026, 11, 10, 9, 0)


@pytest.fixture
def motor(tmp_path):
    return Motor(db.conectar(), maestros.cargar(), tmp_path)


@pytest.fixture(scope="module")
def procesado(tmp_path_factory):
    mo = Motor(db.conectar(), maestros.cargar(), tmp_path_factory.mktemp("adj"))
    for x in maestros.leer_buzon_excel():
        mo.recibir_mensaje(x)
    return mo


def comp(n):
    return n, (maestros.COMPROBANTES / n).read_bytes()


def msg(quien="jacosta", adj=(), cuerpo="", asunto="Reembolso", id_="X1", fecha=T0, **kw):
    return {"id": id_, "fecha": fecha, "remitente": f"{quien}@edusur-demo.com.py", "asunto": asunto, "cuerpo": cuerpo,
            "adjuntos": [comp(a) for a in adj], **kw}


def factura(monkeypatch, total, fecha="2026-11-09", numero="001-001-0000001", items=None, moneda="PYG", **kw):
    """Simula la lectura de una factura legal válida."""
    d = {"legible": True, "confianza": 1.0, "emisor": "Proveedor", "ruc_emisor": "1-1", "ruc_cliente": "80099000-5",
         "timbrado": "1", "numero": numero, "fecha": fecha, "moneda": moneda, "total": total, "detalle": "", "metodo": "x",
         "direccion": "", "items": items or [], **kw}
    monkeypatch.setattr(extraccion, "leer_comprobante", lambda n, c: [dict(d)])


# --- Los 32 correos entregados -------------------------------------------------------------------
@pytest.mark.parametrize("mensaje,estado,monto,codigos", [
    ("MSG-001", "PENDIENTE_APROBACION", 85000, set()),
    ("MSG-002", "PENDIENTE_APROBACION", 450000, set()),
    ("MSG-003", "RECHAZADA", 0, {"DUPLICADO"}),
    ("MSG-004", "PENDIENTE_APROBACION", 380000, set()),
    ("MSG-005", "PENDIENTE_APROBACION", 300000, {"SOBRE_TOPE"}),
    ("MSG-006", "OBSERVADA", None, {"SIN_COMPROBANTE"}),
    ("MSG-007", "OBSERVADA", 1100000, {"HOTEL_EN_SEDE"}),
    ("MSG-008", "PENDIENTE_APROBACION", 110000, set()),
    ("MSG-009", "RECHAZADA", 0, {"DESVINCULADO"}),
    ("MSG-010", "OBSERVADA", 2800000, {"SIN_APROBACION_PREVIA"}),
    ("MSG-012", "PENDIENTE_APROBACION", 98000, set()),
    ("MSG-014", "RECHAZADA", 0, {"FUERA_DE_PLAZO"}),
    ("MSG-015", "PENDIENTE_APROBACION", 60000, set()),
    ("MSG-016", "PENDIENTE_APROBACION", 130000, {"MONTO_DISTINTO"}),
    ("MSG-017", "PENDIENTE_APROBACION", 120000, set()),
    ("MSG-018", "EN_REVISION", None, {"DOCUMENTO_EXTERIOR", "SIN_TIPO_CAMBIO"}),
    ("MSG-019", "OBSERVADA", 2300000, {"SIN_APROBACION_PREVIA"}),
    ("MSG-020", "PENDIENTE_APROBACION", 500000, {"NO_REEMBOLSABLE", "SOBRE_TOPE"}),
    ("MSG-021", "PENDIENTE_APROBACION", 70000, {"FECHA_DISTINTA"}),
    ("MSG-022", "PENDIENTE_APROBACION", 88000, set()),  # corregida por MSG-023
    ("MSG-024", "OBSERVADA", 600000, {"HOTEL_EN_SEDE", "SOBRE_TOPE", "FECHA_DISTINTA"}),
    ("MSG-025", "OBSERVADA", None, {"ILEGIBLE"}),
    ("MSG-026", "RECHAZADA", 0, {"DUPLICADO", "FUERA_DE_PLAZO"}),
    ("MSG-027", "PENDIENTE_APROBACION", 350000, set()),
    ("MSG-029", "PENDIENTE_APROBACION", 130000, {"SOBRE_TOPE_MENSUAL"}),
    ("MSG-031", "RECHAZADA", 0, {"AREA_NO_HABILITADA"}),
    ("MSG-032", "PENDIENTE_APROBACION", 95000, set())])
def test_caso(procesado, mensaje, estado, monto, codigos):
    f = procesado.con.execute("SELECT * FROM solicitudes WHERE mensaje_id=?", (mensaje,)).fetchall()
    assert len(f) == 1
    s = db.a_dict(f[0])
    assert (s["estado"], s["monto_reembolsable"], {h["codigo"] for h in s["hallazgos"]}) == (estado, monto, codigos)


@pytest.mark.parametrize("mensaje,clase", [("MSG-011", "REMITENTE_NO_AUTORIZADO"), ("MSG-030", "CONSULTA"),
                                           ("MSG-023", "CORRECCION")])
def test_correos_que_no_crean_solicitud(procesado, mensaje, clase):
    c = procesado.con.execute("SELECT clasificacion FROM mensajes WHERE id=?", (mensaje,)).fetchone()[0]
    n = procesado.con.execute("SELECT COUNT(*) FROM solicitudes WHERE mensaje_id=?", (mensaje,)).fetchone()[0]
    assert (c, n) == (clase, 0)


def test_un_pdf_con_tres_tickets_y_una_planilla(procesado):
    q = "SELECT monto_reembolsable FROM solicitudes WHERE mensaje_id=? ORDER BY id"
    assert [f[0] for f in procesado.con.execute(q, ("MSG-013",))] == [45000, 52000, 38000]
    assert {f[0] for f in procesado.con.execute("SELECT estado FROM solicitudes WHERE mensaje_id='MSG-028'")} == {"OBSERVADA"}


def test_no_responde_a_externos(procesado):
    assert not procesado.con.execute("SELECT 1 FROM notificaciones WHERE destinatario LIKE '%gmail%'").fetchone()


# --- Aprobadores ---------------------------------------------------------------------------------
@pytest.mark.parametrize("emp,nivel,fecha,previos,esperado", [
    ("E009", 1, T0, (), "E008"),                             # jefe inmediato
    ("E001", 1, T0, (), "E002"),                             # Gerencia General -> Finanzas
    ("E015", 1, T0, (), "E004"),                             # sin jefe cargado -> gerencia del área
    ("E020", 1, T0, (), "E003"),                             # jefe inexistente (E021)
    ("E019", 1, datetime(2026, 11, 16), (), "E018"),         # Silvia todavía trabaja
    ("E019", 1, datetime(2026, 11, 17), (), "E003"),         # primer día de vacaciones -> suplente
    ("E019", 1, datetime(2026, 11, 30, 23), (), "E003"),     # último día incluido
    ("E019", 1, datetime(2026, 12, 1), (), "E018"),          # volvió
    ("E012", 1, T0, ("E004",), "E001"),                      # Diego no tiene suplente -> su superior
    ("E009", 2, T0, ("E008",), "E002"),                      # segunda firma: Finanzas
    ("E002", 1, T0, (), "E001"), ("E002", 2, T0, ("E001",), "E007"),
    ("E005", 2, T0, ("E002",), "E001")])                     # Finanzas ya firmó como jefe
def test_aprobador(emp, nivel, fecha, previos, esperado):
    assert reglas.elegir_aprobador(emp, nivel, maestros.cargar(), fecha, previos)[0] == esperado


def test_nadie_es_su_propio_aprobador():
    m = maestros.cargar()
    for e in m.empleados:
        for nivel in (1, 2):
            assert e not in [a for a, _ in reglas.candidatos(e, nivel, m)]


def test_control_de_acceso_en_la_decision(motor):
    motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    for quien in ("E009", "E003", "E006"):
        with pytest.raises(ErrorNegocio):
            motor.decidir(1, quien, True, "", T0)
    with pytest.raises(ErrorNegocio):
        motor.decidir(1, "E008", False, " ", T0)  # rechazar exige motivo
    motor.decidir(1, "E008", True, "", T0)
    with pytest.raises(ErrorNegocio):
        motor.decidir(1, "E008", True, "", T0)  # doble clic


def test_recordatorio_y_escalamiento(motor):
    motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    asunto = "SELECT COUNT(*) FROM notificaciones WHERE asunto LIKE 'Recordatorio%'"
    motor.tick(T0 + timedelta(hours=23))
    assert motor.con.execute(asunto).fetchone()[0] == 0
    motor.tick(T0 + timedelta(hours=24))
    motor.tick(T0 + timedelta(hours=30))
    assert motor.con.execute(asunto).fetchone()[0] == 1
    assert motor.aprobacion_abierta(1)["aprobador_id"] == "E008"
    assert motor.tick(T0 + timedelta(hours=48)) == 1
    assert motor.aprobacion_abierta(1)["aprobador_id"] == "E003"
    with pytest.raises(ErrorNegocio):
        motor.decidir(1, "E008", True, "", T0 + timedelta(hours=49))


def test_cadena_agotada_no_queda_en_el_limbo(motor):
    motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    t = T0
    for _ in range(8):
        t += timedelta(hours=48)
        motor.tick(t)
    assert db.solicitud(motor.con, 1)["estado"] == "EN_REVISION"


def test_aprobador_que_sale_de_vacaciones(motor):
    motor.recibir_mensaje(msg("dinsfran", ["C010_captura_app_movilidad.png"], fecha=datetime(2026, 11, 16, 20)))
    motor.m.empleados["E003"].update(desde=datetime(2026, 11, 17), hasta=datetime(2026, 11, 20))
    motor.tick(datetime(2026, 11, 17, 8))
    assert motor.aprobacion_abierta(1)["aprobador_id"] == "E008"


def test_segunda_aprobacion_y_completar(motor):
    motor.recibir_mensaje(msg("sramirez", ["C007_factura_capacitacion.pdf"]))
    with pytest.raises(ErrorNegocio):
        motor.completar(1, "E009", T0, justificacion="no es mía")
    motor.completar(1, "E008", T0, aprobacion_previa=("mail.pdf", b"%PDF-1.4 correo"))
    motor.decidir(1, "E003", True, "", T0)
    assert db.solicitud(motor.con, 1)["estado"] == "PENDIENTE_APROBACION"
    motor.decidir(1, "E002", True, "", T0)
    assert db.solicitud(motor.con, 1)["estado"] == "APROBADA"


# --- Montos y política ---------------------------------------------------------------------------
@pytest.mark.parametrize("total,dias,estado", [(1, 30, "PENDIENTE_APROBACION"), (1, 31, "RECHAZADA")])
def test_borde_de_plazo(motor, monkeypatch, total, dias, estado):
    factura(monkeypatch, 50000, (T0 - timedelta(days=dias)).strftime("%Y-%m-%d"))
    motor.recibir_mensaje(msg(adj=["C012_factura_almuerzo.pdf"], asunto="almuerzo"))
    assert db.solicitud(motor.con, 1)["estado"] == estado


@pytest.mark.parametrize("propina,esperado", [(10000, 110000), (15000, 110000)])
def test_propina(motor, monkeypatch, propina, esperado):
    factura(monkeypatch, 100000 + propina, items=[{"cantidad": 1, "descripcion": "Menú", "total": 100000},
                                                  {"cantidad": 1, "descripcion": "Propina", "total": propina}])
    motor.recibir_mensaje(msg(adj=["C012_factura_almuerzo.pdf"], asunto="almuerzo"))
    assert db.solicitud(motor.con, 1)["monto_reembolsable"] == esperado


def test_factura_a_otro_nombre(motor, monkeypatch):
    factura(monkeypatch, 50000, ruc_cliente="999-9")
    motor.recibir_mensaje(msg(adj=["C012_factura_almuerzo.pdf"], asunto="almuerzo"))
    assert db.solicitud(motor.con, 1)["hallazgos"][0]["codigo"] == "RUC_INCORRECTO"


def test_moneda_extranjera_con_tipo_de_cambio_y_tope(motor):
    motor.recibir_mensaje(msg("maquino", ["C013_invoice_online.pdf"], fecha=datetime(2026, 11, 18)))
    with pytest.raises(ErrorNegocio):
        motor.resolver_revision(1, "E005", T0, "no soy administrador")
    motor.resolver_revision(1, "E006", datetime(2026, 11, 18), "Compra urgente validada", tipo_cambio=6000.0)
    s = db.solicitud(motor.con, 1)
    assert (s["estado"], s["monto_reembolsable"]) == ("PENDIENTE_APROBACION", 270000)


def test_montos_en_texto():
    assert extraccion.montos("son ciento veinte mil guaraníes.") == [120000]
    assert extraccion.montos("sede san lorenzo 380000 del 5-nov-2026") == [380000]
    assert extraccion.montos("11/11 45.000, 12/11 52.000, 13/11 38.000.") == [45000, 52000, 38000]
    assert extraccion.montos("un millón doscientos mil guaraníes") == [1200000]
    assert extraccion.montos("quiero saber cómo hago") == []


# --- Fallas técnicas -----------------------------------------------------------------------------
def test_ia_caida_deriva_a_persona(motor, monkeypatch):
    def caida(*_):
        raise ia.IANoDisponible("Sin conexión")
    monkeypatch.setattr(ia, "leer", caida)
    motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    assert db.solicitud(motor.con, 1)["estado"] == "EN_REVISION"
    motor.resolver_revision(1, "E006", T0, "Leído a mano", categoria="Movilidad", monto_comprobante=85000, fecha_gasto="2026-11-03")
    assert db.solicitud(motor.con, 1)["estado"] == "PENDIENTE_APROBACION"


def test_ia_sin_credenciales_no_rompe(monkeypatch):
    for v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("IA_FORZAR_API", "1")
    monkeypatch.setattr(ia, "_claude", lambda *_: (_ for _ in ()).throw(ia.IANoDisponible("sin credenciales")))
    assert extraccion.leer_comprobante(*comp("C001_ticket_taxi.png"))[0]["legible"] is None


def test_baja_confianza_va_a_revision(motor, monkeypatch):
    factura(monkeypatch, 50000, confianza=0.6)
    motor.recibir_mensaje(msg(adj=["C012_factura_almuerzo.pdf"], asunto="almuerzo"))
    assert db.solicitud(motor.con, 1)["estado"] == "EN_REVISION"


def test_reproceso_no_duplica(motor):
    x = msg(adj=["C001_ticket_taxi.png"])
    motor.recibir_mensaje(x)
    assert motor.recibir_mensaje(x) == "YA_PROCESADO"
    assert motor.con.execute("SELECT COUNT(*) FROM solicitudes").fetchone()[0] == 1


def test_todo_o_nada(motor, monkeypatch):
    def romper(*_, **__):
        raise RuntimeError("corte")
    monkeypatch.setattr(motor, "_aplicar", romper)
    with pytest.raises(RuntimeError):
        motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    for t in ("solicitudes", "mensajes", "eventos"):
        assert motor.con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


def test_archivos_invalidos(motor):
    x = msg()
    x["adjuntos"] = [("virus.exe", b"MZ")]
    assert motor.recibir_mensaje(x) == "ADJUNTO_INVALIDO"
    with pytest.raises(ValueError):
        extraccion.validar_archivo("falso.pdf", b"MZ...")
    assert extraccion.leer_comprobante("roto.pdf", b"%PDF-1.4 basura")[0]["legible"] is False


def test_bitacora_inmutable(motor):
    motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    for q in ("DELETE FROM eventos", "UPDATE eventos SET actor='x'"):
        with pytest.raises(sqlite3.IntegrityError):
            motor.con.execute(q)


def test_cola_de_avisos_reintenta(motor):
    motor.notificar(T0, "a@b", "hola", "x")

    def falla(*_):
        raise requests.ConnectionError
    t = T0
    correo.despachar(motor.con, falla, t)
    assert correo.despachar(motor.con, lambda *_: None, t) == 0  # todavía en espera
    for _ in range(6):
        t += timedelta(hours=2)
        correo.despachar(motor.con, falla, t)
    assert motor.con.execute("SELECT estado FROM notificaciones").fetchone()[0] == "FALLIDA"


def test_graph_reintenta_y_lee(monkeypatch):
    for k in ("TENANT_ID", "CLIENT_ID", "CLIENT_SECRET", "BUZON"):
        monkeypatch.setenv(f"GRAPH_{k}", "x")

    class R:
        headers = {"Retry-After": "7"}

        def __init__(self, cod, j=None):
            self.status_code, self.j = cod, j

        def json(self):
            return self.j

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(str(self.status_code))

    class Sesion:
        def __init__(self):
            self.r = [R(200, {"access_token": "t", "expires_in": 3600}), R(429), R(200, {"value": [{
                "id": "g1", "internetMessageId": "<1>", "subject": "Taxi", "hasAttachments": True,
                "body": {"contentType": "html", "content": "<p>Gs. 85.000</p>"}, "receivedDateTime": "2026-11-03T12:15:00Z",
                "from": {"emailAddress": {"address": "JAcosta@edusur-demo.com.py"}}}]}),
                R(200, {"value": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": "t.png",
                                   "contentBytes": base64.b64encode(b"\x89PNG").decode()}]})]

        def request(self, *_, **__):
            return self.r.pop(0)
    esperas = []
    m = list(correo.Graph(Sesion(), esperas.append).leer_buzon())
    assert esperas == [7] and m[0]["cuerpo"] == "Gs. 85.000" and m[0]["adjuntos"] == [("t.png", b"\x89PNG")]


# --- ERP -----------------------------------------------------------------------------------------
def test_lote_erp(motor, tmp_path):
    motor.recibir_mensaje(msg(adj=["C001_ticket_taxi.png"], asunto="=HYPERLINK(1)"))
    motor.recibir_mensaje(msg("avillalba", ["C024_factura_almuerzo.pdf"], id_="X2", fecha=datetime(2026, 11, 20)))
    motor.decidir(1, "E008", True, "", T0)
    motor.decidir(2, "E002", True, "", datetime(2026, 11, 20))
    with pytest.raises(ErrorNegocio):
        erp.generar_lote(motor, "E009", T0, tmp_path)
    lote = erp.generar_lote(motor, "E006", T0, tmp_path)
    filas = list(csv.DictReader((tmp_path / f"{lote}.csv").open(encoding="utf-8-sig"), delimiter=";"))
    assert [(f["ID_Solicitud"], f["Importe"]) for f in filas] == [("SOL-00001", "85000")]  # no la propia
    assert filas[0]["Concepto"].startswith("'=")  # sin inyección de fórmulas
    with pytest.raises(ErrorNegocio):
        erp.generar_lote(motor, "E006", T0, tmp_path)  # nada se envía dos veces
    erp.generar_lote(motor, "E007", T0, tmp_path)
    assert erp.confirmar_pago(motor, lote, "E006", T0) == 1


def test_auditoria_del_maestro():
    r = {(f[0], f[1]) for f in auditoria.auditar(maestros.cargar(), datetime(2026, 12, 2))}
    assert {(5, "Pago duplicado"), (7, "Autoaprobación"), (16, "Autoaprobación"), (15, "Pagado sin fecha de aprobación"),
            (12, "Sin segunda aprobación"), (16, "Sin segunda aprobación"), (18, "Sobre el tope"),
            (26, "Gasto posterior a la desvinculación"), (13, "Beneficiario vacío"), (3, "Aprobación demorada")} <= r


# --- Portal --------------------------------------------------------------------------------------
@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTH_MODO", raising=False)
    from reembolsos.web import crear_app
    ruta = tmp_path / "web.db"
    Motor(db.conectar(ruta), maestros.cargar(), tmp_path).recibir_mensaje(msg(adj=["C001_ticket_taxi.png"]))
    c = crear_app(ruta, tmp_path).test_client()

    def entrar(quien):
        t = re.search(r'name="csrf" value="(\w+)"', c.get("/ingreso").text)[1]
        c.post("/ingreso", data={"usuario": quien, "csrf": t})
        return t
    c.entrar = entrar
    return c


def test_portal_permisos_y_csrf(cliente):
    assert cliente.get("/solicitud/1").status_code == 302
    t = cliente.entrar("E012")  # ajeno a la solicitud
    assert cliente.get("/solicitud/1").status_code == 404
    assert cliente.get("/solicitud/1/archivo").status_code == 404
    assert cliente.get("/panel").status_code == 403
    assert cliente.post("/panel/lote", data={"csrf": t}).status_code == 403
    t = cliente.entrar("E008")
    assert cliente.post("/solicitud/1/decidir", data={"decision": "aprobar"}).status_code == 400
    r = cliente.post("/solicitud/1/decidir", data={"decision": "aprobar", "csrf": t}, follow_redirects=True)
    assert "Aprobada" in r.text
    cliente.entrar("E006")
    assert cliente.get("/panel").status_code == 200
    assert cliente.get("/salud").status_code == 200


def test_portal_alta(cliente):
    t = cliente.entrar("E009")
    with (maestros.COMPROBANTES / "C001_ticket_taxi.png").open("rb") as f:
        r = cliente.post("/nueva", data={"csrf": t, "motivo": "taxi", "monto": "85.000", "comprobante": (f, "t.png")},
                         content_type="multipart/form-data", follow_redirects=True)
    assert "ya está en SOL-00001" in r.text


def test_portal_en_produccion_exige_identidad(tmp_path, monkeypatch):
    from reembolsos.web import crear_app
    monkeypatch.setenv("AUTH_MODO", "proxy")
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError):
        crear_app(tmp_path / "x.db")
    monkeypatch.setenv("FLASK_SECRET_KEY", "k")
    c = crear_app(tmp_path / "x.db").test_client()
    assert c.get("/").status_code == 403
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "jacosta@edusur-demo.com.py"}).status_code == 200
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "hsanabria@edusur-demo.com.py"}).status_code == 403


# --- Comprobantes de prueba del portal ------------------------------------------------------------
@pytest.mark.parametrize("caso,estado,monto", [
    ("almuerzo", "PENDIENTE_APROBACION", 85000), ("sobre-tope", "PENDIENTE_APROBACION", 120000),
    ("con-vino", "PENDIENTE_APROBACION", 70000), ("fuera-de-plazo", "RECHAZADA", 0),
    ("otro-ruc", "OBSERVADA", 75000), ("diplomado", "OBSERVADA", 2000000)])
def test_comprobante_de_prueba(motor, caso, estado, monto):
    pdf = pruebas.factura(caso, motor.m.cfg["ruc_empresa"], hoy=T0)
    motor.recibir_mensaje(msg(categoria=pruebas.CASOS[caso][2]) | {"adjuntos": [(f"{caso}.pdf", pdf)]})
    s = db.solicitud(motor.con, 1)
    assert (s["estado"], s["monto_reembolsable"]) == (estado, monto)
