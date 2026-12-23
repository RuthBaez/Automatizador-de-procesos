"""Indicadores y Excel de solicitudes procesadas."""
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import db
from .auditoria import auditar
from .erp import seguro
from .motor import NOMBRE_ESTADO
from .reglas import dt

COLORES = {"Pagada": "D9EAD3", "Enviada al ERP": "D9EAD3", "Aprobada": "D9EAD3", "Rechazada": "F4CCCC", "Alta": "F4CCCC",
           "Observada: falta información": "FFF2CC", "Media": "FFF2CC", "En revisión de Administración": "FCE5CD",
           "Pendiente de aprobación": "CFE2F3"}


def indicadores(con):
    """Se calculan sobre la bitácora y las aprobaciones: no requieren carga manual."""
    def uno(q, *a):
        return con.execute(q, a).fetchone()[0] or 0
    total = uno("SELECT COUNT(*) FROM solicitudes")
    manual = uno("SELECT COUNT(DISTINCT solicitud_id) FROM eventos WHERE accion='EN_REVISION'")
    horas = [(dt(f["decidida"]) - dt(f["recibida"])).total_seconds() / 3600 for f in con.execute(
        "SELECT s.recibida, MAX(a.decidida) decidida FROM solicitudes s JOIN aprobaciones a ON a.solicitud_id=s.id "
        "WHERE s.estado IN ('APROBADA','EN_LOTE_ERP','PAGADA') AND a.decision='APROBADA' GROUP BY s.id")]
    # Solo se compara donde ambos montos se conocen; si no, el "ahorro" incluiría gastos sin resolver.
    evitado = uno("SELECT SUM(COALESCE(monto_comprobante,monto_declarado)) FROM solicitudes WHERE estado='RECHAZADA' "
                  "AND moneda='PYG'")
    ajustado = uno("SELECT SUM(MAX(COALESCE(monto_declarado,0),monto_comprobante)-monto_reembolsable) FROM solicitudes "
                   "WHERE estado IN ('PENDIENTE_APROBACION','APROBADA','EN_LOTE_ERP','PAGADA') AND moneda='PYG'")
    return {"total": total, "estados": {NOMBRE_ESTADO[f[0]]: f[1] for f in con.execute(
                "SELECT estado,COUNT(*) FROM solicitudes GROUP BY estado ORDER BY 2 DESC")},
            "sin_intervencion": round(100 * (total - manual) / total) if total else 0,
            "horas_aprobacion": round(sum(horas) / len(horas), 1) if horas else None,
            "escaladas": uno("SELECT COUNT(*) FROM aprobaciones WHERE decision='ESCALADA'"),
            "a_pagar": uno("SELECT SUM(monto_reembolsable) FROM solicitudes WHERE estado IN "
                           "('APROBADA','EN_LOTE_ERP','PAGADA')"),
            "rechazado": evitado, "ajustado": ajustado,
            "avisos_fallidos": uno("SELECT COUNT(*) FROM notificaciones WHERE estado='FALLIDA'"),
            "ia": uno("SELECT COUNT(*) FROM solicitudes WHERE metodo_extraccion LIKE 'IA%'")}


def _hoja(wb, titulo, encabezado, filas, anchos, nota=None):
    h = wb.create_sheet(titulo)
    if nota:
        h.append([nota])
        h["A1"].font = Font(italic=True, color="666666")
    h.append(encabezado)
    n = h.max_row
    for c in h[n]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E79")
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for f in filas:
        h.append([seguro(v) for v in f])
        for c in h[h.max_row]:
            c.alignment = Alignment(wrap_text=True, vertical="top")
            if c.value in COLORES:
                c.fill = PatternFill("solid", fgColor=COLORES[c.value])
            if isinstance(c.value, int) and c.value > 999:
                c.number_format = "#,##0"
    for i, a in enumerate(anchos, 1):
        h.column_dimensions[get_column_letter(i)].width = a
    h.freeze_panes = h.cell(n + 1, 1)
    h.auto_filter.ref = f"A{n}:{get_column_letter(len(encabezado))}{h.max_row}"


def exportar(motor, ruta, corte, nota):
    con, E = motor.con, motor.m.empleados
    f = lambda v: dt(v).strftime("%d/%m/%Y %H:%M") if v else ""
    k = indicadores(con)
    wb = openpyxl.Workbook()
    r = wb.active
    r.title = "Resumen"
    clases = dict(con.execute("SELECT clasificacion,COUNT(*) FROM mensajes GROUP BY 1").fetchall())
    for fila in [["Reembolsos procesados – corte " + corte.strftime("%d/%m/%Y %H:%M")], [nota], [],
                 ["Correos recibidos", sum(clases.values())], *[["   " + c, n] for c, n in clases.items()], [],
                 ["Solicitudes (una por comprobante)", k["total"]], *[["   " + e, n] for e, n in k["estados"].items()], [],
                 ["Aprobado para pago (Gs.)", k["a_pagar"]], ["Rechazado por política (Gs.)", k["rechazado"]],
                 ["Descontado por topes y diferencias (Gs.)", k["ajustado"]],
                 ["Sin intervención de Administración (%)", k["sin_intervencion"]],
                 ["Comprobantes que necesitaron IA", k["ia"]]]:
        r.append(fila)
    r["A1"].font = Font(bold=True, size=14)
    r["A2"].alignment = Alignment(wrap_text=True, vertical="top")
    r.row_dimensions[2].height = 75
    r.column_dimensions["A"].width, r.column_dimensions["B"].width = 62, 16
    for fila in r.iter_rows(min_row=4, min_col=2, max_col=2):
        fila[0].number_format = "#,##0"

    sol = [db.a_dict(x) for x in con.execute("SELECT * FROM solicitudes ORDER BY id")]
    ultimo = {a["solicitud_id"]: a for a in con.execute("SELECT * FROM aprobaciones ORDER BY id")}

    def aprobador(s, campo):
        a = ultimo.get(s["id"])
        return "" if not a else {"n": E[a["aprobador_id"]]["nombre"], "r": a["razon"], "f": f(a["decidida"])}[campo]
    _hoja(wb, "Solicitudes", ["ID", "Correo", "Recibida", "Empleado", "Área", "Categoría", "Fecha del gasto", "Moneda",
                              "Monto solicitado", "Monto comprobante", "Monto a reembolsar", "N° comprobante", "Emisor",
                              "Estado", "Motivo / observación", "Alertas para el aprobador", "Aprobador",
                              "Por qué ese aprobador", "Fecha de decisión", "Lote ERP", "Cómo se leyó"],
          [[db.codigo(s["id"]), s["mensaje_id"], f(s["recibida"]), E[s["empleado_id"]]["nombre"],
            E[s["empleado_id"]]["area"], s["categoria"], s["fecha_gasto"] and dt(s["fecha_gasto"]).strftime("%d/%m/%Y"),
            s["moneda"], s["monto_declarado"],
            s["monto_comprobante"] / 100 if s["moneda"] != "PYG" and s["monto_comprobante"] else s["monto_comprobante"],
            s["monto_reembolsable"] if s["estado"] not in ("OBSERVADA", "EN_REVISION") else "A definir",
            s["numero"] or ("Ticket" if s["archivo"] else ""), s["emisor"], NOMBRE_ESTADO[s["estado"]], s["motivo"],
            " ".join(x["texto"] for x in s["hallazgos"] if x["severidad"] == "ALERTA"), aprobador(s, "n"),
            aprobador(s, "r"), aprobador(s, "f"), s["lote"], s["metodo_extraccion"]] for s in sol],
          [11, 10, 16, 19, 16, 18, 12, 8, 12, 12, 13, 17, 26, 20, 60, 40, 19, 28, 16, 21, 20])
    _hoja(wb, "Correos", ["Correo", "Fecha", "Remitente", "Asunto", "Adjunto", "Clasificación", "Resultado"],
          [[x["id"], f(x["fecha"]), x["remitente"], x["asunto"], x["adjuntos"], x["clasificacion"], x["detalle"]]
           for x in con.execute("SELECT * FROM mensajes ORDER BY fecha")], [10, 16, 32, 30, 34, 26, 40])
    _hoja(wb, "Aprobaciones", ["Solicitud", "Nivel", "Aprobador", "Motivo de asignación", "Asignada", "Vence", "Decisión",
                               "Fecha", "Comentario"],
          [[db.codigo(a["solicitud_id"]), a["nivel"], E[a["aprobador_id"]]["nombre"], a["razon"], f(a["asignada"]),
            f(a["vence"]), a["decision"] or "PENDIENTE", f(a["decidida"]), a["comentario"]]
           for a in con.execute("SELECT * FROM aprobaciones ORDER BY id")], [12, 7, 20, 48, 16, 16, 13, 16, 30])
    _hoja(wb, "Trazabilidad", ["Fecha", "Solicitud", "Actor", "Acción", "Detalle"],
          [[f(e["fecha"]), db.codigo(e["solicitud_id"]) if e["solicitud_id"] else "", e["actor"], e["accion"], e["detalle"]]
           for e in con.execute("SELECT * FROM eventos ORDER BY id")], [16, 12, 20, 22, 80])
    _hoja(wb, "Notificaciones", ["Fecha", "Tipo", "Para", "Asunto", "Contenido", "Estado"],
          [[f(n["fecha"]), n["tipo"], n["destinatario"], n["asunto"], n["cuerpo"], n["estado"]]
           for n in con.execute("SELECT * FROM notificaciones ORDER BY id")], [16, 10, 32, 48, 80, 12],
          "Avisos generados por el sistema. En la demo se encolan; no se envió ningún correo real.")
    _hoja(wb, "Auditoria_Maestro", ["N° registro", "Hallazgo", "Gravedad", "Empleado", "Monto Gs.", "Detalle"],
          auditar(motor.m, corte), [11, 34, 10, 22, 13, 80],
          "Controles aplicados al Excel maestro histórico (28 registros). Un registro puede tener varios hallazgos.")
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    wb.save(ruta)
