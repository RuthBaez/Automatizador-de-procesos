"""Portal: el colaborador carga y consulta, el jefe aprueba, Administración ve excepciones y genera lotes."""
import hmac
import io
import os
import secrets
import uuid
from datetime import datetime

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for

from . import db, erp, maestros, pruebas, reporte
from .motor import NOMBRE_ESTADO, ErrorNegocio, Motor
from .reglas import dt, gs


def crear_app(ruta_db=None, ruta_adjuntos=None):
    app = Flask(__name__)
    modo = os.getenv("AUTH_MODO", "demo")
    clave = os.getenv("FLASK_SECRET_KEY")
    if modo != "demo" and not clave:
        raise RuntimeError("Definí FLASK_SECRET_KEY fuera del modo demo.")
    app.config.update(SECRET_KEY=clave or secrets.token_hex(32), MAX_CONTENT_LENGTH=25 * 1024 * 1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=modo != "demo")
    m = maestros.cargar()
    ruta_db = ruta_db or maestros.SALIDA / "reembolsos.db"
    maestros.SALIDA.mkdir(exist_ok=True)

    @app.before_request
    def preparar():
        if request.endpoint in ("static", "salud"):
            return None
        g.motor = Motor(db.conectar(ruta_db), m, ruta_adjuntos or maestros.SALIDA / "adjuntos")
        if modo == "demo":
            g.yo = m.empleados.get(session.get("usuario"))
        else:  # el proxy de Entra ID autentica y agrega este encabezado; el puerto no debe quedar expuesto
            g.yo = m.por_correo(request.headers.get("X-MS-CLIENT-PRINCIPAL-NAME"))
        if g.yo and g.yo["estado"] == "Desvinculado":
            g.yo = None
        if request.method == "POST" and not hmac.compare_digest(session.get("csrf", ""), request.form.get("csrf", "-")):
            abort(400, "La página venció. Volvé a cargarla.")
        if not g.yo and request.endpoint != "ingreso":
            return redirect(url_for("ingreso")) if modo == "demo" else abort(403)
        g.admin = bool(g.yo) and g.yo["id"] in m.cfg["administradores"]
        g.auditor = g.admin or (bool(g.yo) and g.yo["id"] in m.cfg["auditores"])
        return None

    @app.teardown_request
    def cerrar(_):
        if "motor" in g:
            g.motor.con.close()

    @app.context_processor
    def comunes():
        session.setdefault("csrf", secrets.token_hex(16))
        pend = 0
        if g.get("yo"):
            pend = g.motor.con.execute("SELECT COUNT(*) FROM aprobaciones WHERE decision IS NULL AND aprobador_id=?",
                                       (g.yo["id"],)).fetchone()[0]
        return {"csrf": session["csrf"], "gs": gs, "codigo": db.codigo, "E": m.empleados, "ESTADO": NOMBRE_ESTADO,
                "yo": g.get("yo"), "admin": g.get("admin"), "auditor": g.get("auditor"), "pend": pend, "modo": modo,
                "fh": lambda v: dt(v).strftime("%d/%m/%Y %H:%M") if v else "—",
                "fd": lambda v: dt(v).strftime("%d/%m/%Y") if v else "—"}

    @app.errorhandler(ErrorNegocio)
    def negocio(e):
        flash(str(e), "error")
        return redirect(request.referrer or url_for("inicio"))

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def error(e):
        textos = {400: ("La página venció", "Volvé a cargarla e intentá de nuevo."),
                  403: ("No tenés permiso para ver esta página", "Si creés que es un error, consultá con Administración."),
                  404: ("No encontramos lo que buscás", "Puede que no exista o que no tengas acceso.")}
        titulo, texto = textos[e.code]
        return render_template("error.html", titulo=titulo, texto=texto), e.code

    def archivo(campo):
        f = request.files.get(campo)
        return (f.filename, f.read()) if f and f.filename else None

    def visible(id_):
        """Autorización por solicitud: dueño, quien la aprueba o aprobó, Administración y auditoría."""
        s = db.solicitud(g.motor.con, id_) or abort(404)
        aprobo = g.motor.con.execute("SELECT 1 FROM aprobaciones WHERE solicitud_id=? AND aprobador_id=?",
                                     (id_, g.yo["id"])).fetchone()
        if not (g.auditor or aprobo or s["empleado_id"] == g.yo["id"]):
            abort(404)
        return s

    @app.route("/ingreso", methods=["GET", "POST"])
    def ingreso():
        if modo != "demo":
            abort(404)
        if request.method == "POST":
            session["usuario"] = request.form["usuario"]
            return redirect(url_for("inicio"))
        return render_template("ingreso.html", personas=[e for e in m.empleados.values() if e["estado"] != "Desvinculado"])

    @app.get("/")
    def inicio():
        filas = g.motor.con.execute("SELECT * FROM solicitudes WHERE empleado_id=? ORDER BY id DESC", (g.yo["id"],))
        return render_template("lista.html", titulo="Mis solicitudes", filas=[db.a_dict(f) for f in filas], propias=True)

    @app.route("/nueva", methods=["GET", "POST"])
    def nueva():
        if request.method == "GET":
            return render_template("nueva.html", politica=m.politica)
        comp, previa = archivo("comprobante"), archivo("aprobacion_previa")
        if not comp:
            raise ErrorNegocio("Adjuntá el comprobante.")
        if comp[0].lower().endswith(".xlsx"):
            raise ErrorNegocio("Adjuntá el comprobante en PDF, PNG o JPG; ya no hace falta la planilla.")
        monto = maestros.a_monto(request.form.get("monto"))
        ruta_previa = None
        if previa:
            from .extraccion import validar_archivo
            try:
                validar_archivo(*previa, m.cfg["tamano_maximo_mb"])
            except ValueError as e:
                raise ErrorNegocio(str(e)) from e
            ruta_previa = g.motor._guardar_archivo(*previa)[0]
        categoria = request.form.get("categoria")
        msg = {"id": f"WEB-{uuid.uuid4().hex[:12]}", "canal": "Portal", "fecha": datetime.now().replace(microsecond=0),
               "remitente": g.yo["correo"], "asunto": request.form.get("motivo", "").strip()[:200] or "Reembolso",
               "cuerpo": f"Monto {gs(monto)}" if monto else "", "adjuntos": [comp],
               "categoria": categoria if categoria in m.politica else None, "aprobacion_previa": ruta_previa,
               "justificacion": request.form.get("justificacion", "").strip() or None}
        clase = g.motor.recibir_mensaje(msg)
        f = g.motor.con.execute("SELECT id FROM solicitudes WHERE mensaje_id=? ORDER BY id", (msg["id"],)).fetchone()
        if not f:
            detalle = g.motor.con.execute("SELECT detalle FROM mensajes WHERE id=?", (msg["id"],)).fetchone()[0]
            raise ErrorNegocio(detalle or clase)
        flash("Solicitud registrada. Abajo está el resultado de la validación.", "ok")
        return redirect(url_for("detalle", id_=f["id"]))

    @app.get("/solicitud/<int:id_>")
    def detalle(id_):
        s, con = visible(id_), g.motor.con
        abierta = g.motor.aprobacion_abierta(id_)
        return render_template("detalle.html", s=s, categorias=m.politica, abierta=abierta,
                               puedo=abierta and abierta["aprobador_id"] == g.yo["id"],
                               eventos=con.execute("SELECT * FROM eventos WHERE solicitud_id=? ORDER BY id", (id_,)).fetchall())

    @app.get("/solicitud/<int:id_>/archivo")
    def ver_archivo(id_):
        s = visible(id_)
        if not s["ruta"]:
            abort(404)
        r = send_file(s["ruta"], download_name=s["archivo"])
        r.headers["X-Content-Type-Options"] = "nosniff"
        return r

    @app.get("/aprobar")
    def aprobar():
        filas = g.motor.con.execute("SELECT s.*, a.vence FROM solicitudes s JOIN aprobaciones a ON a.solicitud_id=s.id "
                                    "WHERE a.decision IS NULL AND a.aprobador_id=? ORDER BY a.vence", (g.yo["id"],))
        return render_template("lista.html", titulo="Para aprobar", filas=[db.a_dict(f) for f in filas], propias=False)

    @app.post("/solicitud/<int:id_>/<accion>")
    def accion(id_, accion):
        visible(id_)
        ahora, F = datetime.now().replace(microsecond=0), request.form
        if accion == "decidir":
            g.motor.decidir(id_, g.yo["id"], F.get("decision") == "aprobar", F.get("comentario"), ahora)
        elif accion == "completar":
            g.motor.completar(id_, g.yo["id"], ahora, archivo("comprobante"), archivo("aprobacion_previa"),
                              F.get("justificacion"))
        elif accion == "revisar":
            try:
                fecha = F.get("fecha_gasto") and datetime.strptime(F["fecha_gasto"], "%Y-%m-%d").strftime("%Y-%m-%d")
                tc = float(F["tipo_cambio"].replace(".", "").replace(",", ".")) if F.get("tipo_cambio") else None
            except ValueError as e:
                raise ErrorNegocio("Revisá la fecha y el tipo de cambio.") from e
            categoria = F.get("categoria") if F.get("categoria") in m.politica else None
            g.motor.resolver_revision(id_, g.yo["id"], ahora, F.get("comentario"), F.get("decision") == "rechazar",
                                      categoria=categoria, fecha_gasto=fecha, tipo_cambio=tc,
                                      monto_comprobante=maestros.a_monto(F.get("monto")), numero=F.get("numero"),
                                      timbrado=F.get("timbrado"), ruc_cliente=F.get("ruc_cliente"))
        else:
            abort(404)
        flash("Listo, quedó registrado.", "ok")
        return redirect(url_for("detalle", id_=id_))

    @app.get("/panel")
    def panel():
        if not g.auditor:
            abort(403)
        estado, con = request.args.get("estado"), g.motor.con
        filas = con.execute("SELECT * FROM solicitudes WHERE ? IS NULL OR estado=? ORDER BY id DESC", (estado, estado))
        return render_template("panel.html", k=reporte.indicadores(con), filas=[db.a_dict(f) for f in filas], estado=estado,
                               alertas=con.execute("SELECT * FROM notificaciones WHERE tipo='ALERTA' ORDER BY id DESC "
                                                   "LIMIT 12").fetchall(),
                               lotes=con.execute("SELECT * FROM lotes ORDER BY fecha DESC").fetchall())

    @app.post("/panel/<accion>")
    def operar(accion):
        ahora = datetime.now().replace(microsecond=0)
        if not g.admin:
            abort(403)
        if accion == "lote":
            flash(f"Lote {erp.generar_lote(g.motor, g.yo['id'], ahora, maestros.SALIDA / 'lotes')} generado.", "ok")
        elif accion == "pago":
            flash(f"{erp.confirmar_pago(g.motor, request.form['lote'], g.yo['id'], ahora)} solicitudes pagadas.", "ok")
        elif accion == "plazos":
            flash(f"Control de plazos ejecutado: {g.motor.tick(ahora)} escaladas.", "ok")
        else:
            abort(404)
        return redirect(url_for("panel"))

    @app.get("/lote/<id_>.<ext>")
    def bajar_lote(id_, ext):
        if not g.admin:
            abort(403)
        if ext not in ("csv", "xlsx") or not g.motor.con.execute("SELECT 1 FROM lotes WHERE id=?", (id_,)).fetchone():
            abort(404)
        return send_file(maestros.SALIDA / "lotes" / f"{id_}.{ext}", as_attachment=True)

    @app.get("/pruebas")
    def ver_pruebas():
        if modo != "demo":
            abort(404)
        return render_template("pruebas.html", casos=pruebas.CASOS)

    @app.get("/pruebas/<caso>.pdf")
    def bajar_prueba(caso):
        if modo != "demo":
            abort(404)
        if caso == "aprobacion-previa":
            return send_file(maestros.RAIZ / "datos" / "demo" / "Aprobacion_previa_diplomado.pdf", as_attachment=True,
                             download_name="aprobacion_previa.pdf")
        if caso not in pruebas.CASOS:
            abort(404)
        contenido = pruebas.factura(caso, m.cfg["ruc_empresa"])
        return send_file(io.BytesIO(contenido), mimetype="application/pdf", as_attachment=True,
                         download_name=f"{caso}.pdf")

    @app.get("/salud")
    def salud():
        """Para el monitor externo. No revela datos del negocio."""
        try:
            con = db.conectar(ruta_db)
            fallidos = con.execute("SELECT COUNT(*) FROM notificaciones WHERE estado='FALLIDA'").fetchone()[0]
            con.close()
        except Exception:
            return {"estado": "error", "base": False}, 503
        latido = maestros.SALIDA / "latido.txt"
        minutos = (datetime.now() - datetime.fromisoformat(latido.read_text())).total_seconds() / 60 if latido.exists() else None
        bien = modo == "demo" or (minutos is not None and minutos < 20)
        return {"estado": "ok" if bien and not fallidos else "degradado", "base": True, "avisos_fallidos": fallidos,
                "minutos_desde_ultimo_ciclo": minutos}, 200 if bien else 503

    return app
