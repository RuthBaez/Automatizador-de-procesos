"""Auditoría del Excel maestro histórico: qué controles fallaron cuando el proceso era manual."""
from collections import defaultdict
from datetime import timedelta

from .reglas import gs


def auditar(m, corte):
    """Devuelve filas (N°, tipo, gravedad, empleado, monto, detalle)."""
    r = []

    def anotar(x, tipo, gravedad, detalle):
        r.append((x["n"], tipo, gravedad, x["nombre"] or "(vacío)", x["monto"], detalle))

    por_numero = defaultdict(list)
    for x in m.historico:
        if x["numero"] and x["numero"] != "Ticket":
            por_numero[x["numero"]].append(x)
    for num, xs in por_numero.items():
        for x in xs[1:]:
            pagado = all(y["estado"] == "pagado" for y in xs)
            anotar(x, "Pago duplicado" if pagado else "Comprobante repetido", "Alta",
                   f"La factura {num} ya estaba en el registro N° {xs[0]['n']}. Recuperar {gs(x['monto'])}.")
    ids = {e["nombre"]: e for e in m.empleados.values()}
    acumulado = defaultdict(int)
    for x in m.historico:
        pol, emp = m.politica.get(x["categoria"]), ids.get(x["nombre"])
        if x["nombre"] and x["nombre"] == x["aprobador"]:
            anotar(x, "Autoaprobación", "Alta", f"{x['nombre']} aprobó su propio gasto.")
        if x["estado"] == "pagado" and not x["fecha_aprobacion"]:
            anotar(x, "Pagado sin fecha de aprobación", "Alta", "No hay constancia de cuándo se aprobó.")
        if (x["monto"] or 0) > m.cfg["umbral_segunda_aprobacion"] and x["estado"] in ("pagado", "aprobado"):
            anotar(x, "Sin segunda aprobación", "Alta", "Supera Gs. 1.500.000 y solo consta una firma.")
        if emp and emp["estado"] == "Desvinculado" and x["fecha"] and x["fecha"] > emp["desde"]:
            anotar(x, "Gasto posterior a la desvinculación", "Alta",
                   f"Gasto del {x['fecha']:%d/%m/%Y}; baja el {emp['desde']:%d/%m/%Y}. Estado: {x['estado']}. No pagar.")
        if not x["nombre"]:
            anotar(x, "Beneficiario vacío", "Alta", "Se pagó sin identificar a la persona.")
        if pol and x["monto"] > pol["tope"]:
            anotar(x, "Sobre el tope", "Media", f"Tope de {x['categoria']}: {gs(pol['tope'])}; "
                   f"exceso {gs(x['monto'] - pol['tope'])}.")
        if pol and pol["mensual"] and x["nombre"] and x["fecha"] and x["estado"] != "rechazado":
            k = (x["nombre"], x["categoria"], x["fecha"].year, x["fecha"].month)
            acumulado[k] += x["monto"]
            if acumulado[k] > pol["mensual"]:
                anotar(x, "Sobre el tope mensual", "Media", f"Acumulado {gs(acumulado[k])}.")
        if x["estado"] == "pendiente" and corte - x["carga"] > timedelta(hours=48):
            anotar(x, "Aprobación demorada", "Media", f"{(corte - x['carga']).days} días sin respuesta al {corte:%d/%m/%Y}.")
        if x["categoria_cruda"] not in m.politica:
            anotar(x, "Categoría inexistente", "Baja", f"«{x['categoria_cruda']}» no está en la política; se trató como "
                   f"{x['categoria']}.")
        problemas = []
        if isinstance(x["monto_crudo"], str):
            problemas.append("monto guardado como texto")
        if isinstance(x["fecha_cruda"], str):
            problemas.append("fecha guardada como texto")
        if x["estado_crudo"] not in ("Pagado", "Pendiente", "Aprobado", "Rechazado"):
            problemas.append(f"estado escrito «{x['estado_crudo']}»")
        if problemas:
            anotar(x, "Dato mal cargado", "Baja", ", ".join(problemas).capitalize() + ".")
    return sorted(r, key=lambda f: ({"Alta": 0, "Media": 1, "Baja": 2}[f[2]], f[0]))
