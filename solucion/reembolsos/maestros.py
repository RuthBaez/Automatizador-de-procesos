"""Carga de configuración y datos maestros (jerarquía, política e histórico)."""
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import openpyxl

RAIZ = Path(__file__).resolve().parent.parent
EXCEL = RAIZ / "datos" / "Prueba_Automatizacion_Datos.xlsx"
COMPROBANTES = RAIZ / "datos" / "Comprobantes"
SALIDA = Path(os.getenv("SALIDA_DIR") or RAIZ / "salida")


@dataclass
class Maestros:
    cfg: dict
    empleados: dict = field(default_factory=dict)
    politica: dict = field(default_factory=dict)
    historico: list = field(default_factory=list)

    def por_correo(self, correo):
        correo = (correo or "").strip().lower()
        return next((e for e in self.empleados.values() if e["correo"] == correo), None)


def a_fecha(v):
    """Convierte fechas de Excel o texto (dd/mm/aaaa, dd-mm-aa) a datetime; None si no es posible."""
    if isinstance(v, datetime):
        return v
    for f in ("%d/%m/%Y", "%d-%m-%Y", "%d-%m-%y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(v).strip(), f)
        except ValueError:
            pass
    return None


def a_monto(v):
    """'Gs 140.000', '98.000' o 98000 -> 98000. El punto es separador de miles."""
    if isinstance(v, (int, float)):
        return int(v)
    d = re.sub(r"\D", "", str(v or ""))
    return int(d) if d else None


def _filas(hoja, encabezado=3):
    it = hoja.iter_rows(min_row=encabezado, values_only=True)
    cols = next(it)
    for i, fila in enumerate(it, encabezado + 1):
        if any(c is not None for c in fila):
            yield i, dict(zip(cols, fila))


def cargar(excel=EXCEL, config=RAIZ / "config.json"):
    m = Maestros(json.loads(Path(config).read_text("utf-8")))
    wb = openpyxl.load_workbook(excel, data_only=True)
    for _, f in _filas(wb["Jerarquia_Aprobadores"]):
        m.empleados[f["ID_Empleado"]] = {
            "id": f["ID_Empleado"], "nombre": f["Nombre"], "correo": f["Correo"].lower(),
            "area": f["Área"], "cargo": f["Cargo"], "jefe": f["ID_Jefe_Inmediato"],
            "estado": f["Estado"], "desde": f["Estado_Desde"], "hasta": f["Estado_Hasta"],
            "suplente": f["ID_Suplente_Aprobación"]}
    for _, f in _filas(wb["Politica_Gastos"]):
        if f["Tope_por_Comprobante_Gs"] is None:
            break  # a partir de aquí siguen las reglas generales en texto
        mensual = f["Tope_Mensual_por_Empleado_Gs"]
        m.politica[f["Categoría"]] = {
            "tope": f["Tope_por_Comprobante_Gs"],
            "mensual": mensual if isinstance(mensual, (int, float)) else None,
            "factura": str(f["Requiere_Factura_Legal"]).startswith("Sí"),
            "aprobacion_previa": "previa" in (f["Condición_Adicional"] or "").lower()}
    nombres = {e["nombre"]: e["id"] for e in m.empleados.values()}
    for i, f in _filas(wb["Maestro_Reembolsos"]):
        cat = (f["Categoría"] or "").strip()
        est = (f["Estado"] or "").strip().lower()
        m.historico.append({
            "fila": i, "n": f["N°"], "nombre": f["Empleado"], "empleado": nombres.get(f["Empleado"]),
            "fecha": a_fecha(f["Fecha_Gasto"]), "fecha_cruda": f["Fecha_Gasto"],
            "carga": f["Fecha_Carga"], "categoria": {"Taxi": "Movilidad"}.get(cat, cat),
            "categoria_cruda": cat, "descripcion": f["Descripción"],
            "monto": a_monto(f["Monto_Gs"]), "monto_crudo": f["Monto_Gs"],
            "numero": f["N°_Comprobante"], "aprobador": f["Aprobado_Por"],
            "fecha_aprobacion": f["Fecha_Aprobación"],
            "estado": {"aprob.": "aprobado"}.get(est, est), "estado_crudo": f["Estado"],
            "pago": f["Fecha_Pago"]})
    return m


def leer_buzon_excel(excel=EXCEL):
    """Bandeja simulada: devuelve los correos en el mismo formato que correo.BuzonGraph."""
    wb = openpyxl.load_workbook(excel, data_only=True)
    for _, f in _filas(wb["Solicitudes_Recibidas"]):
        nombres = [a.strip() for a in (f["Adjuntos"] or "").split(";") if a.strip()]
        yield {"id": f["ID_Mensaje"], "fecha": f["Fecha_Hora_Recepción"],
               "remitente": f["Remitente"].lower(), "asunto": f["Asunto"] or "",
               "cuerpo": f["Cuerpo_del_Correo"] or "",
               "adjuntos": [(n, (COMPROBANTES / n).read_bytes()) for n in nombres]}
