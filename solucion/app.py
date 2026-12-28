"""Punto de entrada para Vercel. En local se sigue usando `python -m reembolsos web`.

Vercel solo permite escribir en /tmp y lo borra cuando recicla la instancia: la base se vuelve a
crear con los datos de ejemplo. Sirve para pruebas, no para producción.
"""
import os
import time

if os.getenv("VERCEL"):
    os.environ.setdefault("SALIDA_DIR", "/tmp/salida")
    os.environ["TZ"] = "America/Asuncion"
    time.tzset()
    # Sin una clave fija, cada instancia firmaría las sesiones distinto y el portal pediría ingresar de nuevo.
    if not os.getenv("FLASK_SECRET_KEY"):
        raise RuntimeError("Falta la variable FLASK_SECRET_KEY en Vercel.")

from reembolsos import maestros
from reembolsos.__main__ import demo
from reembolsos.web import crear_app

if not (maestros.SALIDA / "reembolsos.db").exists():
    demo()

app = crear_app()
