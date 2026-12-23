"""Reglas de negocio. Funciones puras: reciben datos y devuelven un veredicto, sin tocar base ni red.

Severidades: RECHAZA > REVISA (Administración) > OBSERVA (falta algo del colaborador) > AJUSTA > ALERTA.
Solo se rechaza automáticamente por hechos objetivos, siempre con el motivo a la vista.
"""
import re
from collections import namedtuple
from datetime import datetime

from .extraccion import NO_REEMBOLSABLE, plano

ESTADOS = {"RECHAZA": "RECHAZADA", "REVISA": "EN_REVISION", "OBSERVA": "OBSERVADA"}
# Excepciones que Administración puede aceptar con motivo. Las demás exigen completar el dato.
ACEPTABLES = {"DESVINCULADO", "BAJA_CONFIANZA", "POSIBLE_DUPLICADO", "FECHA_FUTURA", "DOCUMENTO_EXTERIOR",
              "SUMA_INCONSISTENTE"}
Veredicto = namedtuple("Veredicto", "estado monto hallazgos")


def gs(n):
    return f"Gs. {n:,.0f}".replace(",", ".") if n is not None else "—"


def dt(v):
    return datetime.fromisoformat(v) if isinstance(v, str) else v


def clave_comprobante(s):
    """Identidad única: timbrado + número. Los tickets sin número usan la huella del archivo."""
    if s.get("timbrado") and s.get("numero"):
        return f"{s['timbrado']}|{s['numero']}"
    if s.get("ruc_emisor") and s.get("numero"):
        return f"{s['ruc_emisor']}|{s['numero']}"
    return f"archivo|{s['huella']}" if s.get("huella") else None


def evaluar(s, m, otras, ahora):
    """s: solicitud; m: Maestros; otras: resto de solicitudes no rechazadas."""
    h = []
    cfg, emp = m.cfg, m.empleados[s["empleado_id"]]
    pol = m.politica.get(s["categoria"])

    def hallar(codigo, severidad, texto):
        if severidad == "REVISA" and codigo in (s.get("aceptados") or []):
            severidad, texto = "ALERTA", f"Aceptado por Administración: {texto}"
        h.append({"codigo": codigo, "severidad": severidad, "texto": texto})

    fecha, recibida = dt(s.get("fecha_gasto")), dt(s["recibida"])
    # --- Persona -------------------------------------------------------------------------------
    if emp["estado"] == "Desvinculado":
        if fecha and fecha > emp["desde"]:
            hallar("DESVINCULADO", "RECHAZA", f"El gasto es del {fecha:%d/%m/%Y}, posterior a la desvinculación "
                   f"({emp['desde']:%d/%m/%Y}).")
        else:
            hallar("DESVINCULADO", "REVISA", "Colaborador desvinculado: Administración define con RR. HH.")
    # --- Comprobante ---------------------------------------------------------------------------
    if not s.get("archivo") or s.get("legible") == 0 or s.get("legible") is None:
        if not s.get("archivo"):
            hallar("SIN_COMPROBANTE", "OBSERVA", "Falta adjuntar el comprobante.")
        elif s.get("legible") == 0:
            hallar("ILEGIBLE", "OBSERVA", "El comprobante no se puede leer. Enviá una foto nítida, de frente y con luz, "
                   "o el PDF original.")
        else:
            hallar("LECTURA_PENDIENTE", "REVISA", "No se pudo leer automáticamente; requiere carga manual.")
    else:
        if (s.get("confianza") or 0) < cfg["confianza_minima_ia"]:
            hallar("BAJA_CONFIANZA", "REVISA", f"Lectura con confianza {s.get('confianza')}: verificar a mano.")
        if not fecha or s.get("monto_comprobante") is None:
            hallar("DATOS_FALTANTES", "REVISA", "No se identificó la fecha o el total del comprobante.")
    if not pol:
        hallar("SIN_CATEGORIA", "REVISA", "No se pudo determinar la categoría del gasto.")
    # --- Duplicados ----------------------------------------------------------------------------
    clave = clave_comprobante(s)
    for o in otras:
        if clave and o["clave"] == clave:
            hallar("DUPLICADO", "RECHAZA", f"El comprobante ya está en SOL-{o['id']:05d}.")
        elif (clave and fecha and o["empleado_id"] == s["empleado_id"] and not s.get("numero")
              and o["fecha_gasto"] and dt(o["fecha_gasto"]) == fecha
              and o["monto_comprobante"] == s.get("monto_comprobante")):
            hallar("POSIBLE_DUPLICADO", "REVISA", f"Mismo día y monto que SOL-{o['id']:05d}.")
    for x in m.historico:
        if x["estado"] == "rechazado":
            continue
        if s.get("numero") and x["numero"] == s["numero"] and x["monto"] == s.get("monto_comprobante"):
            hallar("DUPLICADO", "RECHAZA", f"La factura {s['numero']} ya figura en el maestro histórico, N° {x['n']} "
                   f"({x['estado']}).")
        elif (not s.get("numero") and fecha and x["empleado"] == s["empleado_id"] and x["fecha"] == fecha
              and x["monto"] == s.get("monto_comprobante")):
            hallar("POSIBLE_DUPLICADO", "REVISA", f"Mismo día y monto que el registro histórico N° {x['n']}.")
    # --- Plazo y fechas ------------------------------------------------------------------------
    if fecha:
        dias = (recibida.date() - fecha.date()).days
        if dias > cfg["plazo_dias"]:
            hallar("FUERA_DE_PLAZO", "RECHAZA", f"Se presentó {dias} días después del gasto; el plazo es de "
                   f"{cfg['plazo_dias']}.")
        if dias < 0:
            hallar("FECHA_FUTURA", "REVISA", "El comprobante tiene fecha posterior a la solicitud.")
        dec = dt(s.get("fecha_declarada"))
        if dec and dec.date() != fecha.date():
            hallar("FECHA_DISTINTA", "ALERTA", f"El correo dice {dec:%d/%m/%Y} y el comprobante {fecha:%d/%m/%Y}; "
                   "se usa la del comprobante.")
    # --- Requisitos de la política -------------------------------------------------------------
    if pol and s.get("legible"):
        if pol["factura"] and s["moneda"] == "PYG" and not (s.get("timbrado") and s.get("numero")):
            hallar("SIN_FACTURA_LEGAL", "OBSERVA", "La categoría exige factura legal con timbrado.")
        if pol["factura"] and s.get("ruc_cliente") != cfg["ruc_empresa"]:
            hallar("RUC_INCORRECTO", "OBSERVA", f"La factura debe estar a nombre de la empresa (RUC {cfg['ruc_empresa']}).")
        if s["moneda"] != "PYG" and pol["factura"]:
            hallar("DOCUMENTO_EXTERIOR", "REVISA", "Documento del exterior sin timbrado: Finanzas define si es "
                   "aceptable y si la compra correspondía a Compras.")
        items = s.get("items") or []
        if items and sum(i["total"] for i in items) != s["monto_comprobante"]:
            hallar("SUMA_INCONSISTENTE", "REVISA", "Los ítems de la factura no suman el total.")
    if pol and pol["aprobacion_previa"] and not s.get("aprobacion_previa"):
        hallar("SIN_APROBACION_PREVIA", "OBSERVA", f"{s['categoria']} requiere adjuntar la aprobación previa de la "
               "Gerencia del área; no se recibió.")
    if s["categoria"] == "Representación" and not (
            emp["area"] in cfg["areas_representacion"] or emp["cargo"].startswith("Gerente")):
        hallar("AREA_NO_HABILITADA", "RECHAZA", "Representación solo está habilitada para Comercial y Gerencias; "
               f"el colaborador es {emp['cargo']}.")
    if s["categoria"] == "Hospedaje" and s.get("direccion") and not s.get("justificacion"):
        sede = next((c for k, c in cfg["sede_base"].items() if k in emp["cargo"]), cfg["ciudad_por_defecto"])
        if sede in s["direccion"]:
            hallar("HOTEL_EN_SEDE", "OBSERVA", f"El hotel está en {sede}, ciudad base del colaborador. La política cubre "
                   "viajes: falta justificar el alojamiento.")
    # --- Monto ---------------------------------------------------------------------------------
    monto, declarado = s.get("monto_comprobante"), s.get("monto_declarado")
    if s["moneda"] != "PYG" and monto is not None:
        tc = s.get("tipo_cambio") or (fecha and cfg["tipos_de_cambio"].get(f"{s['moneda']}|{fecha:%Y-%m-%d}"))
        if not tc:
            hallar("SIN_TIPO_CAMBIO", "REVISA", f"Falta cargar el tipo de cambio {s['moneda']} del "
                   f"{fecha:%d/%m/%Y}. No se estima." if fecha else "Falta la fecha para convertir la moneda.")
            monto = None
        else:
            monto = round(monto / 100 * tc)
    base = monto
    if monto is not None and s["moneda"] == "PYG":
        if declarado and declarado != monto:
            hallar("MONTO_DISTINTO", "AJUSTA", f"Solicitó {gs(declarado)} y el comprobante es por {gs(monto)}; "
                   "se toma el menor.")
            monto = min(declarado, monto)
        excluidos = [i for i in s.get("items") or [] if re.search(NO_REEMBOLSABLE, plano(i["descripcion"]))]
        if excluidos:
            x = sum(i["total"] for i in excluidos)
            hallar("NO_REEMBOLSABLE", "AJUSTA", f"Se descuentan {gs(x)}: " + ", ".join(i["descripcion"] for i in excluidos))
            monto = max(0, min(monto, base - x))
        propina = sum(i["total"] for i in s.get("items") or [] if "propina" in plano(i["descripcion"]))
        maxima = int((base - propina) * cfg["propina_max"])
        if propina > maxima:
            hallar("PROPINA", "AJUSTA", f"La propina supera el 10%: se descuentan {gs(propina - maxima)}.")
            monto = max(0, min(monto, base - propina + maxima))
    if monto is not None and pol:
        noches = (s.get("noches") or 1) if s["categoria"] == "Hospedaje" else 1
        tope = pol["tope"] * noches
        if monto > tope:
            hallar("SOBRE_TOPE", "AJUSTA", f"Supera el tope de {gs(tope)}" + (f" ({noches} noche/s)" if
                   s["categoria"] == "Hospedaje" else " por comprobante") + f"; se reconoce hasta el tope "
                   f"({gs(monto - tope)} no reembolsables).")
            monto = tope
        if pol["mensual"] and fecha and not any(x["severidad"] == "RECHAZA" for x in h):
            usado = consumo_mensual(s, m, otras, fecha)
            libre = max(0, pol["mensual"] - usado)
            if monto > libre:
                hallar("SOBRE_TOPE_MENSUAL", "AJUSTA" if libre else "RECHAZA",
                       f"Tope mensual {gs(pol['mensual'])}, ya usado {gs(usado)}: se reconocen {gs(libre)}.")
                monto = libre
    estado = next((ESTADOS[sev] for sev in ESTADOS if any(x["severidad"] == sev for x in h)), "PENDIENTE_APROBACION")
    return Veredicto(estado, 0 if estado == "RECHAZADA" else monto, h)


def consumo_mensual(s, m, otras, fecha):
    """Suma lo ya comprometido por la persona en la categoría y el mes DEL GASTO (histórico + solicitudes)."""
    mismo = lambda f: f and (f.year, f.month) == (fecha.year, fecha.month)
    hist = sum(x["monto"] or 0 for x in m.historico if x["empleado"] == s["empleado_id"]
               and x["categoria"] == s["categoria"] and x["estado"] != "rechazado" and mismo(x["fecha"]))
    return hist + sum(o["monto_reembolsable"] or 0 for o in otras if o["empleado_id"] == s["empleado_id"]
                      and o["categoria"] == s["categoria"] and mismo(dt(o["fecha_gasto"])))


# --- Aprobadores ---------------------------------------------------------------------------------
def disponible(emp, fecha):
    if not emp or emp["estado"] == "Desvinculado":
        return False
    return not (emp["desde"] and emp["desde"].date() <= fecha.date()
                and (not emp["hasta"] or fecha.date() <= emp["hasta"].date()))


def candidatos(emp_id, nivel, m, previos=()):
    """Cadena ordenada (aprobador, razón). Se usa el primero disponible; los demás son el escalamiento."""
    E, cfg = m.empleados, m.cfg
    gg, gaf = cfg["id_gerente_general"], cfg["id_gerente_finanzas"]
    emp, cadena = E[emp_id], []
    if nivel == 2:
        cadena = [(gaf, "Segunda aprobación de Administración y Finanzas"), (gg, "Finanzas no puede firmar dos veces"),
                  (E[gaf]["suplente"], "Suplente de Finanzas")]
    elif emp_id == gg:
        cadena = [(gaf, "Finanzas aprueba los gastos de Gerencia General"), (E[gaf]["suplente"], "Suplente de Finanzas")]
    else:
        jefe = E.get(emp["jefe"])
        if jefe and jefe["estado"] != "Desvinculado":
            cadena.append((jefe["id"], "Jefe inmediato"))
        else:
            area = next((e for e in E.values() if e["area"] == emp["area"] and e["jefe"] == gg), None)
            jefe = area or E[gg]
            cadena.append((jefe["id"], "Sin jefe válido en la jerarquía: gerencia del área"))
        cadena.append((jefe["suplente"], f"Suplente de {jefe['nombre']}"))
        cadena += [(jefe["jefe"], f"Superior de {jefe['nombre']}"), (gg, "Gerencia General"), (gaf, "Finanzas")]
    vistos, limpia = {emp_id, None, *previos}, []  # nadie aprueba su propio gasto ni firma dos veces
    for a, razon in cadena:
        if a not in vistos and a in E:
            vistos.add(a)
            limpia.append((a, razon))
    return limpia


def elegir_aprobador(emp_id, nivel, m, fecha, previos=()):
    return next(((a, r) for a, r in candidatos(emp_id, nivel, m, previos) if disponible(m.empleados[a], fecha)), None)


def jerarquia_invalida(emp, m):
    return emp["id"] != m.cfg["id_gerente_general"] and emp["jefe"] not in m.empleados


def requiere_segunda(s, m):
    """Se mide sobre lo solicitado, no sobre lo ajustado: criterio más prudente."""
    return max(s.get("monto_declarado") or 0, s.get("monto_comprobante") or 0
               if s["moneda"] == "PYG" else s.get("monto_reembolsable") or 0) > m.cfg["umbral_segunda_aprobacion"]
