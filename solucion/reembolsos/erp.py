"""Archivo de carga masiva para el ERP y confirmación de pago."""
import csv
import hashlib
import io
from pathlib import Path

import openpyxl

from . import db
from .motor import ErrorNegocio

COLUMNAS = ["Lote", "ID_Solicitud", "Cod_Empleado", "Beneficiario", "Categoria", "Fecha_Gasto", "Timbrado",
            "Nro_Comprobante", "RUC_Proveedor", "Proveedor", "Moneda", "Importe", "Concepto", "Aprobado_Por",
            "Fecha_Aprobacion"]
ANCHOS = (20, 13, 13, 22, 20, 12, 11, 17, 15, 32, 8, 12, 32, 22, 16)


def seguro(v):
    """Evita que un texto del usuario se ejecute como fórmula al abrir el archivo en Excel."""
    return "'" + v if isinstance(v, str) and v[:1] in tuple("=+-@\t\r") else v


def generar_lote(motor, usuario_id, ahora, carpeta):
    """Incluye solo solicitudes aprobadas que nunca salieron en un lote, y nunca las de quien lo genera."""
    con, m = motor.con, motor.m
    if usuario_id not in m.cfg["administradores"]:
        raise ErrorNegocio("Solo Administración genera lotes.")
    with db.transaccion(con):
        filas = [db.a_dict(f) for f in con.execute(
            "SELECT * FROM solicitudes WHERE estado='APROBADA' AND lote IS NULL AND empleado_id<>? ORDER BY id",
            (usuario_id,))]
        if not filas:
            raise ErrorNegocio("No hay solicitudes aprobadas para enviar (las propias las procesa otra persona).")
        lote = f"REEMB-{ahora:%Y%m%d}-{con.execute('SELECT COUNT(*) FROM lotes').fetchone()[0] + 1:03d}"
        quien, datos = m.empleados[usuario_id]["nombre"], []
        for s in filas:
            a = con.execute("SELECT * FROM aprobaciones WHERE solicitud_id=? AND decision='APROBADA' "
                            "ORDER BY nivel DESC", (s["id"],)).fetchone()
            if not a or not s["monto_reembolsable"] or s["monto_reembolsable"] <= 0:
                raise ErrorNegocio(f"{db.codigo(s['id'])} no tiene aprobación o monto válido: lote cancelado.")
            datos.append([seguro(v) for v in (
                lote, db.codigo(s["id"]), s["empleado_id"], m.empleados[s["empleado_id"]]["nombre"], s["categoria"],
                s["fecha_gasto"], s["timbrado"] or "", s["numero"] or "TICKET", s["ruc_emisor"] or "",
                s["emisor"] or "", "PYG", s["monto_reembolsable"], s["descripcion"],
                m.empleados[a["aprobador_id"]]["nombre"], a["decidida"][:10])])
        buf = io.StringIO()
        csv.writer(buf, delimiter=";", lineterminator="\r\n").writerows([COLUMNAS, *datos])
        contenido = buf.getvalue().encode("utf-8-sig")
        total, huella = sum(f["monto_reembolsable"] for f in filas), hashlib.sha256(contenido).hexdigest()
        carpeta = Path(carpeta)
        carpeta.mkdir(parents=True, exist_ok=True)
        (carpeta / f"{lote}.csv").write_bytes(contenido)
        wb = openpyxl.Workbook()
        h = wb.active
        h.title = "Carga_ERP"
        for f in [COLUMNAS, *datos]:
            h.append(f)
        for i, ancho in enumerate(ANCHOS):
            h.column_dimensions["ABCDEFGHIJKLMNO"[i]].width = ancho
        for c in h["L"][1:]:
            c.number_format = "#,##0"
        control = wb.create_sheet("Control")
        for f in (("Lote", lote), ("Cantidad", len(filas)), ("Total Gs.", total), ("Generado por", quien),
                  ("Fecha", ahora.strftime("%d/%m/%Y %H:%M")), ("SHA-256 del CSV", huella)):
            control.append(f)
        control.column_dimensions["A"].width, control.column_dimensions["B"].width = 20, 70
        wb.save(carpeta / f"{lote}.xlsx")
        db.insertar(con, "lotes", {"id": lote, "fecha": ahora.isoformat(), "usuario": usuario_id,
                                   "cantidad": len(filas), "total": total, "sha256": huella})
        for s in filas:
            db.actualizar(con, "solicitudes", s["id"], {"estado": "EN_LOTE_ERP", "lote": lote,
                                                        "actualizada": ahora.isoformat()})
            motor.evento(ahora, s["id"], quien, "EN_LOTE_ERP", lote)
    return lote


def confirmar_pago(motor, lote, usuario_id, ahora):
    """Se ejecuta cuando el ERP confirma el pago del lote; avisa a cada colaborador."""
    if usuario_id not in motor.m.cfg["administradores"]:
        raise ErrorNegocio("Solo Administración confirma pagos.")
    with db.transaccion(motor.con):
        filas = motor.con.execute("SELECT * FROM solicitudes WHERE lote=? AND estado='EN_LOTE_ERP'", (lote,)).fetchall()
        for s in filas:
            db.actualizar(motor.con, "solicitudes", s["id"], {"estado": "PAGADA", "actualizada": ahora.isoformat()})
            motor.evento(ahora, s["id"], motor.m.empleados[usuario_id]["nombre"], "PAGADA", lote)
            motor.notificar(ahora, motor.m.empleados[s["empleado_id"]]["correo"], f"{db.codigo(s['id'])}: Pagada",
                            "Tu reembolso fue pagado.", s["id"])
    return len(filas)
