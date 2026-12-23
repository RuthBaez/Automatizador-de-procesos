"""Orquestación: alta de solicitudes, aprobación, escalamiento y trazabilidad.

Todas las operaciones reciben `ahora`: así se prueban 48 horas de espera sin esperar 48 horas.
"""
import hashlib
import json
import re
from datetime import timedelta
from pathlib import Path

from . import db, extraccion, reglas
from .maestros import SALIDA, a_fecha
from .reglas import gs

ABIERTAS = ("PENDIENTE_APROBACION", "OBSERVADA", "EN_REVISION")
NOMBRE_ESTADO = {"PENDIENTE_APROBACION": "Pendiente de aprobación", "OBSERVADA": "Observada: falta información",
                 "EN_REVISION": "En revisión de Administración", "APROBADA": "Aprobada", "RECHAZADA": "Rechazada",
                 "EN_LOTE_ERP": "Enviada al ERP", "PAGADA": "Pagada"}
CAMPOS_LECTURA = ("emisor", "ruc_emisor", "ruc_cliente", "timbrado", "numero", "legible", "confianza", "direccion")


class ErrorNegocio(Exception):
    """Operación no permitida; el mensaje se muestra tal cual al usuario."""


def _json(v):
    return json.dumps(v, ensure_ascii=False)


def _noches(items):
    return sum(i["cantidad"] for i in items
               if re.search("habitacion|suite", extraccion.plano(i["descripcion"]))) or None


class Motor:
    def __init__(self, con, maestros, adjuntos=SALIDA / "adjuntos"):
        self.con, self.m, self.adjuntos = con, maestros, Path(adjuntos)

    # --- Utilidades ----------------------------------------------------------------------------
    def evento(self, ahora, sol, actor, accion, detalle=""):
        db.insertar(self.con, "eventos", {"fecha": ahora.isoformat(), "solicitud_id": sol, "actor": actor,
                                          "accion": accion, "detalle": detalle})

    def notificar(self, ahora, para, asunto, cuerpo, sol=None, tipo="CORREO"):
        """Solo encola (patrón outbox): si Outlook o Teams están caídos, el proceso no se detiene."""
        db.insertar(self.con, "notificaciones", {
            "fecha": ahora.isoformat(), "tipo": tipo, "destinatario": para, "asunto": asunto, "cuerpo": cuerpo,
            "solicitud_id": sol, "proximo": ahora.isoformat()})

    def alertar(self, ahora, rol, asunto, cuerpo, sol=None):
        self.notificar(ahora, self.m.cfg["alertas"][rol], f"[ALERTA] {asunto}", cuerpo, sol, "ALERTA")

    def _guardar_archivo(self, nombre, contenido):
        self.adjuntos.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256(contenido).hexdigest()
        ruta = self.adjuntos / (h + Path(nombre).suffix.lower())  # nunca se usa el nombre del usuario como ruta
        if not ruta.exists():
            ruta.write_bytes(contenido)
        return str(ruta), h

    def _otras(self, id_=0):
        return [db.a_dict(f) for f in self.con.execute(
            "SELECT * FROM solicitudes WHERE estado<>'RECHAZADA' AND id<>?", (id_,))]

    def _obtener(self, id_):
        s = db.solicitud(self.con, id_)
        if not s:
            raise ErrorNegocio("La solicitud no existe.")
        return s

    def _correo(self, s):
        return self.m.empleados[s["empleado_id"]]["correo"]

    # --- Entrada (correo o portal) -------------------------------------------------------------
    def recibir_mensaje(self, msg, ahora=None):
        """Procesa un mensaje una sola vez, aunque llegue repetido. Devuelve la clasificación."""
        ahora = ahora or msg["fecha"]
        if self.con.execute("SELECT 1 FROM mensajes WHERE id=?", (msg["id"],)).fetchone():
            return "YA_PROCESADO"
        # La lectura (posible llamada a IA) ocurre ANTES de abrir la transacción.
        lecturas, errores = [], []
        for nombre, contenido in msg["adjuntos"]:
            try:
                extraccion.validar_archivo(nombre, contenido, self.m.cfg["tamano_maximo_mb"])
                lecturas.append((nombre, contenido, extraccion.leer_comprobante(nombre, contenido)))
            except ValueError as e:
                errores.append(f"{nombre}: {e}")
        with db.transaccion(self.con):
            clase, detalle = self._clasificar_y_crear(msg, lecturas, errores, ahora)
            db.insertar(self.con, "mensajes", {
                "id": msg["id"], "fecha": msg["fecha"].isoformat(), "remitente": msg["remitente"],
                "asunto": msg["asunto"], "cuerpo": msg["cuerpo"],
                "adjuntos": ", ".join(n for n, _ in msg["adjuntos"]), "clasificacion": clase, "detalle": detalle})
        return clase

    def _clasificar_y_crear(self, msg, lecturas, errores, ahora):
        texto = f"{msg['asunto']}\n{msg['cuerpo']}"
        emp = self.m.por_correo(msg["remitente"])
        if not emp:
            externo = not msg["remitente"].endswith("@" + self.m.cfg["dominio_interno"])
            self.alertar(ahora, "administracion", "Correo de remitente no registrado",
                         f"{msg['remitente']} escribió «{msg['asunto']}». No se creó solicitud ni se respondió.")
            return "REMITENTE_NO_AUTORIZADO", "Dominio externo" if externo else "No figura en la jerarquía"
        if emp["estado"] == "Desvinculado":
            self.alertar(ahora, "ti", "Cuenta activa de persona desvinculada",
                         f"{emp['nombre']} (desvinculado el {emp['desde']:%d/%m/%Y}) sigue enviando solicitudes.")
        declarados = extraccion.montos(texto)
        if not lecturas and errores:
            self.notificar(ahora, emp["correo"], "No pudimos abrir tu adjunto", "; ".join(errores))
            return "ADJUNTO_INVALIDO", "; ".join(errores)
        if not lecturas and not declarados:
            self.notificar(ahora, emp["correo"], "Cómo pedir un reembolso",
                           "Pasajes y Capacitación necesitan la aprobación previa de la Gerencia de tu área ANTES del "
                           "gasto. Luego cargá el comprobante en el portal dentro de los 30 días.")
            return "CONSULTA", "Respuesta automática con las reglas"
        ids = [] if lecturas else [self._alta(emp, msg, texto, {}, declarados[:1], None, ahora)]
        for nombre, contenido, comps in lecturas:
            sueltos = list(declarados)
            for i, c in enumerate(comps):
                dec = declarados[:1]
                if len(comps) > 1:  # varios comprobantes: cada monto declarado se empareja con el suyo
                    dec = [c["total"]] if c.get("total") in sueltos else []
                    if dec:
                        sueltos.remove(dec[0])
                corregida = self._correccion(emp, msg, texto, c, dec, ahora)
                if corregida:
                    return "CORRECCION", f"Actualizó {db.codigo(corregida)}"
                ids.append(self._alta(emp, msg, texto, c, dec, (nombre, contenido, i, len(comps)), ahora))
        return "SOLICITUD", ", ".join(map(db.codigo, ids))

    def _correccion(self, emp, msg, texto, c, dec, ahora):
        """'Corrijo: el monto era…' actualiza la solicitud abierta en vez de crear una segunda."""
        clave = reglas.clave_comprobante(c)
        if not dec or not clave or not re.search(r"corrij|correcci", extraccion.plano(texto)):
            return None
        f = self.con.execute(
            f"SELECT id,monto_declarado FROM solicitudes WHERE clave=? AND empleado_id=? AND estado IN "
            f"({','.join('?' * len(ABIERTAS))})", (clave, emp["id"], *ABIERTAS)).fetchone()
        if not f:
            return None
        self.evento(ahora, f["id"], emp["nombre"], "CORRECCION",
                    f"{msg['id']}: monto declarado {gs(f['monto_declarado'])} → {gs(dec[0])}")
        db.actualizar(self.con, "solicitudes", f["id"], {"monto_declarado": dec[0]})
        self._reevaluar(f["id"], ahora)
        return f["id"]

    def _alta(self, emp, msg, texto, c, dec, archivo, ahora):
        anio, planilla, moneda = msg["fecha"].year, c.get("planilla"), c.get("moneda") or "PYG"
        fecha, fecha_dec = c.get("fecha"), None
        if planilla:
            f = a_fecha(c["fecha_texto"]) or extraccion.fecha_declarada(c["fecha_texto"], anio)
            fecha, dec = f and f.strftime("%Y-%m-%d"), [c["declarado"]]
        elif not archivo:
            f = extraccion.fecha_declarada(texto, anio)
            fecha = f and f.strftime("%Y-%m-%d")
        elif archivo[3] == 1:
            fecha_dec = extraccion.fecha_declarada(texto, anio)
        items = c.get("items") or []
        s = {"mensaje_id": msg["id"], "canal": msg.get("canal", "Correo"), "empleado_id": emp["id"],
             "recibida": msg["fecha"].isoformat(), "descripcion": c["detalle"] if planilla else msg["asunto"],
             "categoria": msg.get("categoria") or (extraccion.clasificar(c["detalle"]) if planilla else
                                                   extraccion.clasificar(c.get("detalle"), c.get("emisor"), texto)),
             "fecha_gasto": fecha, "fecha_declarada": fecha_dec.isoformat() if fecha_dec else None, "moneda": moneda,
             "monto_declarado": dec[0] if dec and moneda == "PYG" else None, "monto_comprobante": c.get("total"),
             "items": items, "noches": _noches(items), "metodo_extraccion": c.get("metodo"),
             "aprobacion_previa": msg.get("aprobacion_previa"), "justificacion": msg.get("justificacion"),
             "tipo_cambio": None, "aceptados": [], "archivo": None, "ruta": None, "huella": None,
             **{k: c.get(k) for k in CAMPOS_LECTURA}}
        if archivo and not planilla:
            ruta, h = self._guardar_archivo(archivo[0], archivo[1])
            s |= {"archivo": archivo[0], "ruta": ruta, "huella": f"{h}#{archivo[2]}"}
        s["clave"] = reglas.clave_comprobante(s) if s["legible"] else None
        v = reglas.evaluar(s, self.m, self._otras(), ahora)
        id_ = db.insertar(self.con, "solicitudes", {**s, "items": _json(items), "aceptados": "[]",
                                                    **self._veredicto(v, ahora)})
        self.evento(ahora, id_, "Sistema", "RECIBIDA",
                    f"{s['canal']} {msg['id']} · lectura: {s['metodo_extraccion'] or 'sin adjunto'}")
        self._aplicar(id_, v, ahora)
        return id_

    @staticmethod
    def _veredicto(v, ahora):
        return {"estado": v.estado, "monto_reembolsable": v.monto, "actualizada": ahora.isoformat(),
                "hallazgos": _json(v.hallazgos),
                "motivo": " ".join(x["texto"] for x in v.hallazgos if x["severidad"] != "ALERTA")}

    def _reevaluar(self, id_, ahora):
        s = self._obtener(id_)
        s["clave"] = reglas.clave_comprobante(s) if s["legible"] else None
        v = reglas.evaluar(s, self.m, self._otras(id_), ahora)
        # Cambió lo que se estaba aprobando: las firmas anteriores dejan de valer.
        self.con.execute("UPDATE aprobaciones SET decision='ANULADA',decidida=?,comentario='Los datos cambiaron' "
                         "WHERE solicitud_id=? AND (decision IS NULL OR decision='APROBADA')", (ahora.isoformat(), id_))
        db.actualizar(self.con, "solicitudes", id_, {"clave": s["clave"], **self._veredicto(v, ahora)})
        self._aplicar(id_, v, ahora)

    def _aplicar(self, id_, v, ahora):
        s = self._obtener(id_)
        emp = self.m.empleados[s["empleado_id"]]
        self.evento(ahora, id_, "Sistema", v.estado, "; ".join(x["codigo"] for x in v.hallazgos) or "Sin hallazgos")
        if v.estado == "PENDIENTE_APROBACION":
            self._asignar(s, 1, ahora)
            if reglas.jerarquia_invalida(emp, self.m):
                self.alertar(ahora, "rrhh", "Jefe inmediato faltante o inexistente", f"{emp['nombre']} tiene como jefe "
                             f"«{emp['jefe'] or 'vacío'}». Se derivó a la gerencia del área; corregir la jerarquía.", id_)
        elif v.estado == "EN_REVISION":
            self.alertar(ahora, "administracion", f"{db.codigo(id_)} requiere revisión", s["motivo"], id_)
        if emp["estado"] != "Desvinculado":
            self.notificar(ahora, emp["correo"], f"{db.codigo(id_)}: {NOMBRE_ESTADO[v.estado]}",
                           s["motivo"] or f"Monto a reembolsar: {gs(v.monto)}.", id_)

    # --- Aprobación ----------------------------------------------------------------------------
    def _asignar(self, s, nivel, ahora, previos=(), prefijo=""):
        # En segunda firma se excluye además a quien ya aprobó la primera.
        previos = [*previos, *(f[0] for f in self.con.execute(
            "SELECT aprobador_id FROM aprobaciones WHERE solicitud_id=? AND decision='APROBADA'", (s["id"],)))]
        elegido = reglas.elegir_aprobador(s["empleado_id"], nivel, self.m, ahora, previos)
        if not elegido:
            db.actualizar(self.con, "solicitudes", s["id"],
                          {"estado": "EN_REVISION", "motivo": "No queda un aprobador disponible."})
            self.evento(ahora, s["id"], "Sistema", "EN_REVISION", "Cadena de aprobación agotada")
            self.alertar(ahora, "finanzas", f"{db.codigo(s['id'])} sin aprobador", "Definir quién aprueba.", s["id"])
            return
        apr, razon = elegido
        vence = ahora + timedelta(hours=self.m.cfg["horas_escalamiento"])
        db.insertar(self.con, "aprobaciones", {
            "solicitud_id": s["id"], "nivel": nivel, "aprobador_id": apr, "asignada": ahora.isoformat(),
            "vence": vence.isoformat(), "razon": prefijo + razon})
        a, e = self.m.empleados[apr], self.m.empleados[s["empleado_id"]]
        self.evento(ahora, s["id"], "Sistema", "ASIGNADA", f"Nivel {nivel} → {a['nombre']} ({prefijo}{razon})")
        self.notificar(ahora, a["correo"], f"Para aprobar: {db.codigo(s['id'])} de {e['nombre']}",
                       f"{s['categoria']} por {gs(s['monto_reembolsable'])}. Responder antes del {vence:%d/%m %H:%M}. "
                       + " ".join(x["texto"] for x in s["hallazgos"]), s["id"])

    def aprobacion_abierta(self, id_):
        return self.con.execute("SELECT * FROM aprobaciones WHERE solicitud_id=? AND decision IS NULL",
                                (id_,)).fetchone()

    def decidir(self, id_, usuario_id, aprobar, comentario, ahora):
        comentario = (comentario or "").strip()
        with db.transaccion(self.con):
            s, a = self._obtener(id_), self.aprobacion_abierta(id_)
            if usuario_id == s["empleado_id"]:
                raise ErrorNegocio("Nadie puede aprobar su propio gasto.")
            if s["estado"] != "PENDIENTE_APROBACION" or not a:
                raise ErrorNegocio("La solicitud ya no está pendiente de aprobación.")
            if a["aprobador_id"] != usuario_id:
                raise ErrorNegocio("Esta solicitud está asignada a otra persona.")
            if not aprobar and not comentario:
                raise ErrorNegocio("Para rechazar, escribí el motivo.")
            quien = self.m.empleados[usuario_id]["nombre"]
            db.actualizar(self.con, "aprobaciones", a["id"], {
                "decision": "APROBADA" if aprobar else "RECHAZADA", "decidida": ahora.isoformat(),
                "comentario": comentario})
            self.evento(ahora, id_, quien, "APROBO" if aprobar else "RECHAZO", f"Nivel {a['nivel']}. {comentario}")
            if aprobar and a["nivel"] == 1 and reglas.requiere_segunda(s, self.m):
                self._asignar(s, 2, ahora)
                return
            nuevo = "APROBADA" if aprobar else "RECHAZADA"
            campos = {"estado": nuevo, "actualizada": ahora.isoformat()}
            if not aprobar:
                campos |= {"motivo": f"Rechazada por {quien}: {comentario}", "monto_reembolsable": 0}
            db.actualizar(self.con, "solicitudes", id_, campos)
            self.notificar(ahora, self._correo(s), f"{db.codigo(id_)}: {NOMBRE_ESTADO[nuevo]}",
                           comentario or f"Se pagarán {gs(s['monto_reembolsable'])} en el próximo lote.", id_)

    def tick(self, ahora):
        """Tarea periódica: recordatorio a las 24 h, escalamiento a las 48 h y relevo de ausentes."""
        escaladas = 0
        for a in self.con.execute("SELECT * FROM aprobaciones WHERE decision IS NULL ORDER BY id").fetchall():
            with db.transaccion(self.con):
                if self.con.execute("SELECT decision FROM aprobaciones WHERE id=?", (a["id"],)).fetchone()[0]:
                    continue  # la persona respondió mientras corría la tarea
                s, apr = self._obtener(a["solicitud_id"]), self.m.empleados[a["aprobador_id"]]
                ausente = not reglas.disponible(apr, ahora)
                if ausente or ahora.isoformat() >= a["vence"]:
                    causa = "ausencia" if ausente else "sin respuesta en 48 h"
                    previos = [f[0] for f in self.con.execute(
                        "SELECT aprobador_id FROM aprobaciones WHERE solicitud_id=? AND nivel=? AND "
                        "decision IS NOT 'ANULADA'", (s["id"], a["nivel"]))]
                    db.actualizar(self.con, "aprobaciones", a["id"], {
                        "decision": "ESCALADA", "decidida": ahora.isoformat(), "comentario": causa})
                    self.evento(ahora, s["id"], "Sistema", "ESCALADA", f"{apr['nombre']}: {causa}")
                    self._asignar(s, a["nivel"], ahora, previos, f"Escalado por {causa}: ")
                    escaladas += 1
                elif not a["recordada"] and \
                        ahora - reglas.dt(a["asignada"]) >= timedelta(hours=self.m.cfg["horas_recordatorio"]):
                    db.actualizar(self.con, "aprobaciones", a["id"], {"recordada": 1})
                    self.notificar(ahora, apr["correo"], f"Recordatorio: {db.codigo(s['id'])} espera tu aprobación",
                                   f"Si no respondés, se escala el {reglas.dt(a['vence']):%d/%m %H:%M}.", s["id"])
                    self.evento(ahora, s["id"], "Sistema", "RECORDATORIO", apr["nombre"])
        return escaladas

    # --- Excepciones ---------------------------------------------------------------------------
    def completar(self, id_, usuario_id, ahora, archivo=None, aprobacion_previa=None, justificacion=None):
        """El colaborador responde una observación; la solicitud vuelve a pasar por todas las reglas."""
        s = self._obtener(id_)
        if s["empleado_id"] != usuario_id or s["estado"] != "OBSERVADA":
            raise ErrorNegocio("Solo quien hizo la solicitud puede completarla, mientras está observada.")
        campos, max_mb = {}, self.m.cfg["tamano_maximo_mb"]
        try:
            if archivo:
                extraccion.validar_archivo(*archivo, max_mb)
                comps = extraccion.leer_comprobante(*archivo)
                if len(comps) != 1 or comps[0].get("planilla"):
                    raise ErrorNegocio("Adjuntá un archivo con un solo comprobante.")
                c, (ruta, h) = comps[0], self._guardar_archivo(*archivo)
                items = c.get("items") or []
                campos |= {k: c.get(k) for k in CAMPOS_LECTURA}
                campos |= {"fecha_gasto": c.get("fecha"), "monto_comprobante": c.get("total"), "archivo": archivo[0],
                           "moneda": c.get("moneda") or "PYG", "ruta": ruta, "huella": h + "#0",
                           "metodo_extraccion": c.get("metodo"), "items": _json(items), "noches": _noches(items)}
            if aprobacion_previa:
                extraccion.validar_archivo(*aprobacion_previa, max_mb)
                campos["aprobacion_previa"] = self._guardar_archivo(*aprobacion_previa)[0]
        except ValueError as e:
            raise ErrorNegocio(str(e)) from e
        if (justificacion or "").strip():
            campos["justificacion"] = justificacion.strip()
        if not campos:
            raise ErrorNegocio("Agregá el dato o archivo solicitado.")
        with db.transaccion(self.con):
            if self._obtener(id_)["estado"] != "OBSERVADA":
                raise ErrorNegocio("La solicitud ya cambió de estado.")
            db.actualizar(self.con, "solicitudes", id_, campos)
            self.evento(ahora, id_, self.m.empleados[usuario_id]["nombre"], "COMPLETO", ", ".join(campos))
            self._reevaluar(id_, ahora)

    def resolver_revision(self, id_, usuario_id, ahora, comentario, rechazar=False, **datos):
        """Administración completa lo que la lectura no resolvió o acepta una excepción, con motivo registrado.

        Después la solicitud sigue necesitando la aprobación del jefe: revisar no es aprobar.
        """
        comentario = (comentario or "").strip()
        with db.transaccion(self.con):
            s = self._obtener(id_)
            if usuario_id not in self.m.cfg["administradores"] or usuario_id == s["empleado_id"]:
                raise ErrorNegocio("No tenés permiso para resolver esta solicitud.")
            if s["estado"] != "EN_REVISION":
                raise ErrorNegocio("La solicitud no está en revisión.")
            if not comentario:
                raise ErrorNegocio("Escribí el motivo de la resolución: queda en la bitácora.")
            quien = self.m.empleados[usuario_id]["nombre"]
            if rechazar:
                db.actualizar(self.con, "solicitudes", id_, {
                    "estado": "RECHAZADA", "motivo": comentario, "monto_reembolsable": 0, "actualizada": ahora.isoformat()})
                self.evento(ahora, id_, quien, "RECHAZO", comentario)
                self.notificar(ahora, self._correo(s), f"{db.codigo(id_)}: Rechazada", comentario, id_)
                return
            lectura = {k: datos[k] for k in ("fecha_gasto", "monto_comprobante", "timbrado", "numero", "ruc_cliente")
                       if datos.get(k)}
            cambios = lectura | {k: datos[k] for k in ("categoria", "tipo_cambio") if datos.get(k)}
            if lectura:
                cambios |= {"legible": 1, "confianza": 1.0, "metodo_extraccion": f"Carga manual: {quien}"}
            aceptados = {x["codigo"] for x in s["hallazgos"] if x["severidad"] == "REVISA"} & reglas.ACEPTABLES
            cambios["aceptados"] = _json(sorted(aceptados | set(s["aceptados"])))
            db.actualizar(self.con, "solicitudes", id_, cambios)
            self.evento(ahora, id_, quien, "REVISO", f"{comentario} {_json(cambios)}")
            self._reevaluar(id_, ahora)
