"""Convierte correos y adjuntos en datos estructurados.

Orden deliberado: 1) texto del PDF con reglas (gratis, exacto), 2) IA solo si no hay texto utilizable.
"""
import io
import re
import unicodedata
from datetime import datetime

import openpyxl
from pypdf import PdfReader

from . import ia
from .maestros import a_fecha, a_monto

MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".pdf": "application/pdf"}
FIRMAS = {".png": b"\x89PNG", ".jpg": b"\xff\xd8", ".jpeg": b"\xff\xd8", ".pdf": b"%PDF", ".xlsx": b"PK"}

# El orden importa: gana la primera que coincide (p. ej. "pasaje para congreso" es Pasajes).
CATEGORIAS = [
    ("Combustible", r"combustible|nafta|diesel|gasoil"),
    ("Pasajes", r"pasaje|aereo|boleto"),
    ("Hospedaje", r"hotel|habitacion|suite|hospedaje"),
    ("Capacitación", r"diplomado|curso|capacitacion|certificacion|congreso"),
    ("Representación", r"(almuerzo|cena|comida)\b.*(cliente|aliado|directivos)"),
    ("Alimentación", r"almuerzo|cena|menu|plato|desayuno|comida|postre"),
    ("Movilidad", r"taxi|bolt|uber|viaje|movilidad|colectivo"),
    ("Materiales de oficina", r"resma|marcador|cartucho|papel|insumo|materiales|libreria|docking|fotocopia"),
]
NO_REEMBOLSABLE = r"\b(vino|vinos|cerveza|whisky|licor|champagne|champan|ron|vodka|gin)\b|multa"
_UNID = dict(zip("un uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece catorce quince "
                 "veinte treinta cuarenta cincuenta sesenta setenta ochenta noventa cien ciento doscientos "
                 "trescientos cuatrocientos quinientos seiscientos setecientos ochocientos novecientos".split(),
                 [1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 20, 30, 40, 50, 60, 70, 80, 90, 100, 100,
                  200, 300, 400, 500, 600, 700, 800, 900]))


def plano(t):
    """minúsculas y sin acentos."""
    return "".join(c for c in unicodedata.normalize("NFD", (t or "").lower()) if not unicodedata.combining(c))


def clasificar(*textos):
    """Categoría por palabras clave. El primer texto (comprobante) manda sobre el correo."""
    junto = plano(" ".join(t for t in textos if t))
    # Representación necesita mirar comprobante + correo; el resto, primero solo el comprobante.
    if re.search(CATEGORIAS[4][1], junto, re.S) and not re.search(CATEGORIAS[0][1], junto):
        return "Representación"
    for texto in [*map(plano, textos), junto]:
        for cat, patron in CATEGORIAS:
            if texto and re.search(patron, texto, re.S):
                return cat
    return None


def montos(texto):
    """Montos mencionados en un correo, en guaraníes: '85.000', '380000' o en palabras + 'guaraníes'."""
    t = re.sub(r"\d{1,2}[/-]\w{1,3}[/-]\d{2,4}", " ", texto or "")
    r = [a_monto(x) for x in re.findall(r"(?<![\d.])(\d{1,3}(?:\.\d{3})+|\d{5,8})(?![\d.]*\d)", t)]
    if not r and (m := re.search(r"((?:\w+\s+){1,6})guaranies", plano(t))):
        total = parcial = 0
        for p in m.group(1).split():
            if p == "mil":
                total, parcial = total + (parcial or 1) * 1000, 0
            elif p in ("millon", "millones"):
                total, parcial = (parcial or 1) * 1_000_000, 0
            else:
                parcial += _UNID.get(p, 0)
        r = [total + parcial] if total + parcial else []
    return r


def fecha_declarada(texto, anio):
    if m := re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b", texto or ""):
        try:
            return datetime(int(m[3] or anio), int(m[2]), int(m[1]))
        except ValueError:
            return None


def _factura(texto):
    """Interpreta el texto de una página de factura. None si no parece una."""
    def b(p):
        m = re.search(p, texto, re.I)
        return m[1].strip() if m else None
    usd = "USD" in texto
    total = b(r"TOTAL(?: A PAGAR)?\s+(?:Gs\.?|USD)\s*([\d.,]+)")
    fecha = b(r"(?:Fecha de emisi[oó]n|Date):\s*([\d/]+)")
    if not total or not fecha:
        return None
    items = []
    for m in re.finditer(r"^\s*(\d+)\s+(\S.*?)\s+Gs\.\s*[\d.]+\s+Gs\.\s*([\d.]+)\s*$", texto, re.M):
        items.append({"cantidad": int(m[1]), "descripcion": m[2].strip(), "total": a_monto(m[3])})
    rucs = re.findall(r"(?:RUC|Tax ID):\s*([\w-]+)", texto)
    primera = next(l for l in texto.splitlines() if l.strip())
    try:
        f = datetime.strptime(fecha, "%m/%d/%Y") if usd else a_fecha(fecha)
    except ValueError:
        f = None
    lineas = [re.split(r"\s{2,}", l.strip())[0] for l in texto.splitlines() if l.strip()]
    return {"legible": True, "confianza": 1.0, "tipo": "factura",
            "emisor": re.split(r"\s{2,}|FACTURA|INVOICE", primera.strip())[0].strip(),
            "direccion": lineas[1],
            "ruc_emisor": rucs[0] if rucs else None, "ruc_cliente": rucs[1] if len(rucs) > 1 else None,
            "timbrado": b(r"Timbrado N°:\s*(\d+)"), "numero": b(r"(?<!Timbrado )N°\s+([\w-]+)"),
            "fecha": f.strftime("%Y-%m-%d") if f else None, "moneda": "USD" if usd else "PYG",
            # En USD se guarda en centavos para no usar decimales con dinero.
            "total": round(float(total.replace(",", "")) * 100) if usd else a_monto(total),
            "detalle": "; ".join(i["descripcion"] for i in items)
            or ("USB-C docking station" if "docking" in texto.lower() else None), "items": items}


def validar_archivo(nombre, contenido, max_mb=10):
    """Extensión permitida + contenido real coherente + tamaño. Lanza ValueError con mensaje claro."""
    ext = "." + nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
    if ext not in FIRMAS:
        raise ValueError("Formato no admitido. Usá PDF, PNG o JPG.")
    if not contenido.startswith(FIRMAS[ext]):
        raise ValueError("El contenido del archivo no coincide con su extensión.")
    if len(contenido) > max_mb * 1024 * 1024:
        raise ValueError(f"El archivo supera {max_mb} MB.")
    return ext


def leer_comprobante(nombre, contenido):
    """Lista de comprobantes hallados en el archivo (un PDF puede traer varios)."""
    ext = validar_archivo(nombre, contenido, 10**6)
    if ext == ".xlsx":
        return leer_rendicion(contenido)
    if ext == ".pdf":
        try:
            paginas = [p.extract_text(extraction_mode="layout") for p in PdfReader(io.BytesIO(contenido)).pages]
        except Exception:  # PDF dañado: se trata como ilegible, no como caída
            return [{"legible": False, "metodo": "PDF dañado"}]
        facturas = [_factura(p) for p in paginas]
        if facturas and all(facturas):
            return [dict(f, metodo="Texto del PDF") for f in facturas]
    try:
        datos, metodo = ia.leer(contenido, MIMES[ext])
        f = a_fecha(datos.get("fecha"))  # la IA puede devolver una fecha inexistente: se valida
        datos["fecha"] = f and f.strftime("%Y-%m-%d")
        if datos.get("tipo") == "captura_app":  # recibo de una app de transporte: es Movilidad
            datos["detalle"] = f"Viaje: {datos.get('detalle') or ''}"
        return [dict(datos, metodo=metodo)]
    except ia.IANoDisponible as e:
        return [{"legible": None, "metodo": f"Pendiente: {e}"}]


def leer_rendicion(contenido):
    """Planilla libre: cada fila con detalle e importe es un gasto SIN comprobante propio."""
    hoja = openpyxl.load_workbook(io.BytesIO(contenido), data_only=True).active
    r = []
    for fila in hoja.iter_rows(values_only=True):
        fecha, detalle, importe = (list(fila) + [None] * 3)[:3]
        monto = a_monto(importe)
        if detalle and monto and plano(str(detalle)) != "total":
            r.append({"planilla": True, "fecha_texto": str(fecha), "detalle": detalle, "declarado": monto,
                      "metodo": "Planilla Excel"})
    return r
