"""Comprobantes ficticios con fecha reciente para probar el portal (solo modo demo).

Los de datos/Comprobantes son de noviembre de 2026: pasado el plazo, se rechazan todos.
"""
import random
from datetime import datetime, timedelta

from .reglas import gs

# clave: (título, qué se espera, categoría, ítems, RUC del cliente o None para el de la empresa, días de antigüedad)
CASOS = {
    "almuerzo": ("Almuerzo correcto", "Pasa a aprobación del jefe.", "Alimentación",
                 [("Almuerzo ejecutivo", 85000)], None, 1),
    "sobre-tope": ("Almuerzo sobre el tope", "Se reconoce solo hasta el tope.", "Alimentación",
                   [("Almuerzo ejecutivo", 180000)], None, 1),
    "con-vino": ("Almuerzo con bebida alcohólica", "Se descuenta el vino.", "Alimentación",
                 [("Menu del dia", 70000), ("Copa de vino", 30000)], None, 1),
    "fuera-de-plazo": ("Factura de hace 45 días", "Se rechaza por plazo.", "Alimentación",
                       [("Almuerzo ejecutivo", 60000)], None, 45),
    "otro-ruc": ("Factura a nombre de otra empresa", "Queda observada.", "Alimentación",
                 [("Almuerzo ejecutivo", 75000)], "80000000-0", 1),
    "diplomado": ("Capacitación de más de Gs. 1.500.000", "Pide aprobación previa y dos firmas.", "Capacitación",
                  [("Diplomado en gestion educativa", 2000000)], None, 1),
}


def _pdf(lineas):
    """PDF de una página con texto en Courier, suficiente para que el lector lo interprete."""
    def escapar(t):
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    texto = "BT /F1 10 Tf 14 TL 50 780 Td " + " ".join(f"({escapar(l)}) '" for l in lineas) + " ET"
    flujo = texto.encode("cp1252")
    objetos = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
               b"<</Length %d>>stream\n%s\nendstream" % (len(flujo), flujo),
               b"<</Type/Font/Subtype/Type1/BaseFont/Courier/Encoding/WinAnsiEncoding>>"]
    pdf, posiciones = bytearray(b"%PDF-1.4\n"), []
    for n, o in enumerate(objetos, 1):
        posiciones.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (n, o)
    inicio = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objetos) + 1)
    pdf += b"".join(b"%010d 00000 n \n" % p for p in posiciones)
    pdf += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objetos) + 1, inicio)
    return bytes(pdf)


def factura(caso, ruc_empresa, hoy=None):
    """Cada descarga trae un número nuevo; subir dos veces el mismo archivo prueba el control de duplicados."""
    _, _, _, items, ruc, dias = CASOS[caso]
    fecha = (hoy or datetime.now()) - timedelta(days=dias)
    monto = lambda n: gs(n).rjust(16)
    return _pdf(["COMERCIO DE PRUEBA S.A.    FACTURA", "Avda. Ficticia 123 - Asunción", "RUC: 80011111-1",
                 "Timbrado N°: 99999999", f"Factura N° 009-009-{random.randrange(10**7):07d}",
                 f"Fecha de emisión: {fecha:%d/%m/%Y}", f"Cliente RUC: {ruc or ruc_empresa}", "",
                 *[f"1  {d:<34}{monto(v)}{monto(v)}" for d, v in items], "",
                 f"TOTAL A PAGAR  {gs(sum(v for _, v in items))}", "", "DOCUMENTO FICTICIO - SOLO PARA PRUEBAS"])
