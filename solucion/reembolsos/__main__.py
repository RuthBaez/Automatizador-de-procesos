"""Línea de comandos:  python -m reembolsos demo | web | servicio"""
import argparse
import logging
import os
import sys
import time
from datetime import datetime, timedelta

from . import correo, db, erp, maestros, reporte
from .motor import Motor

CORTE = datetime(2026, 12, 2, 18, 0)
NOTA_DEMO = ("Datos ficticios. Las DECISIONES DE LOS APROBADORES SON SIMULADAS (aprueban 20 horas después de recibir la "
             "solicitud; Patricia Ortiz no responde SOL-00011, para mostrar el escalamiento). Todo lo demás —lectura, "
             "reglas, asignación, escalamiento, lotes— es el resultado real del sistema.")


def demo():
    """Reproduce noviembre en orden cronológico y genera los entregables en salida/."""
    ruta = maestros.SALIDA / "reembolsos.db"
    maestros.SALIDA.mkdir(exist_ok=True)
    for viejo in [ruta, *maestros.SALIDA.glob("reembolsos.db-*"), *maestros.SALIDA.glob("lotes/REEMB-*")]:
        viejo.unlink(missing_ok=True)
    m = maestros.cargar()
    motor = Motor(db.conectar(ruta), m)
    reloj = datetime(2026, 11, 3, 8, 0)

    def avanzar(hasta):
        nonlocal reloj
        while reloj < hasta:
            reloj = min(reloj + timedelta(hours=1), hasta)
            motor.tick(reloj)
            for a in motor.con.execute("SELECT * FROM aprobaciones WHERE decision IS NULL").fetchall():
                if a["solicitud_id"] == 11 and a["aprobador_id"] == "E003":
                    continue  # Patricia no responde: se verá el recordatorio y el escalamiento
                if reloj - datetime.fromisoformat(a["asignada"]) >= timedelta(hours=20):
                    motor.decidir(a["solicitud_id"], a["aprobador_id"], True, "", reloj)

    for msg in maestros.leer_buzon_excel():
        avanzar(msg["fecha"])
        print(f"{msg['id']}  {motor.recibir_mensaje(msg):<24} {msg['asunto']}")
    avanzar(CORTE)
    lotes = [erp.generar_lote(motor, "E006", CORTE, maestros.SALIDA / "lotes"),  # Andrea: todo menos lo propio
             erp.generar_lote(motor, "E007", CORTE, maestros.SALIDA / "lotes")]  # Ricardo: la solicitud de Andrea
    reporte.exportar(motor, maestros.SALIDA / "Solicitudes_Procesadas.xlsx", CORTE, NOTA_DEMO)
    k = reporte.indicadores(motor.con)
    print("\nEstados:", k["estados"])
    print("Lotes ERP:", ", ".join(lotes), "| Total Gs.", f"{k['a_pagar']:,}".replace(",", "."))
    print("Archivos en:", maestros.SALIDA)


def servicio(cada_min):
    """Proceso continuo de producción: lee el buzón, controla plazos y despacha avisos."""
    log = logging.getLogger("servicio")
    graph = correo.Graph()
    motor = Motor(db.conectar(maestros.SALIDA / "reembolsos.db"), maestros.cargar())
    fallas = 0
    while True:
        ahora = datetime.now()
        try:
            for msg in graph.leer_buzon():
                try:
                    log.info("mensaje %s", motor.recibir_mensaje(msg))
                    graph.marcar_leido(msg)
                except correo.requests.RequestException:
                    raise
                except Exception:  # un correo defectuoso no debe frenar a los demás; queda sin leer y con alerta
                    log.exception("no se pudo procesar un mensaje")
                    clave = f"[ALERTA] No se pudo procesar el correo {msg['id'][:60]}"
                    if not motor.con.execute("SELECT 1 FROM notificaciones WHERE asunto=?", (clave,)).fetchone():
                        motor.alertar(ahora, "ti", clave.removeprefix("[ALERTA] "), "Revisar el registro del servicio.")
            fallas = 0
        except correo.requests.RequestException as e:
            fallas += 1
            log.error("Microsoft 365 no disponible (%s ciclos): %s", fallas, type(e).__name__)
            if fallas == 3:
                motor.alertar(ahora, "ti", "Microsoft 365 no responde", "Tres ciclos seguidos sin leer el buzón.")
        motor.tick(ahora)
        correo.despachar(motor.con, correo.transporte(graph), ahora)
        (maestros.SALIDA / "latido.txt").write_text(ahora.isoformat())  # lo vigila /salud
        time.sleep(cada_min * 60)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="reembolsos")
    p.add_argument("comando", choices=["demo", "web", "servicio"])
    p.add_argument("--puerto", type=int, default=8050)
    p.add_argument("--cada", type=int, default=5, help="minutos entre ciclos del servicio")
    a = p.parse_args()
    if a.comando == "demo":
        demo()
    elif a.comando == "servicio":
        servicio(a.cada)
    else:
        from waitress import serve

        from .web import crear_app
        print(f"Portal en http://127.0.0.1:{a.puerto}  (Ctrl+C para salir)")
        serve(crear_app(), host=os.getenv("HOST", "127.0.0.1"), port=a.puerto)


if __name__ == "__main__":
    main()
